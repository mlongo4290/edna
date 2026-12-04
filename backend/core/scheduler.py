"""Backup scheduler using APScheduler"""
import traceback
from html import escape
from logging import getLogger
from datetime import datetime
from typing import Optional
from concurrent.futures import ThreadPoolExecutor, as_completed
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.cron import CronTrigger

import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders

from core.config import Config
from core.database import DeviceDatabase
from core.engine import BackupEngine
from core.job_tracker import JobTracker
from core.plugin_manager import PluginManager

logger = getLogger(__name__)


class BackupScheduler:
    """Manages scheduled backups using APScheduler"""
    
    def __init__(self, config: Config):
        self.config = config
        self.engine = BackupEngine()
        self.plugin_manager = PluginManager()
        self.database = DeviceDatabase()
        self.scheduler = BackgroundScheduler()
        self.last_run: Optional[datetime] = None
        
        # Setup schedule if enabled
        if config.scheduler.enabled:
            # Determine trigger type
            trigger = None
            schedule_desc = ""
            
            if config.scheduler.cron:
                # Use cron expression
                trigger = CronTrigger.from_crontab(config.scheduler.cron)
                schedule_desc = f"cron '{config.scheduler.cron}'"
            else:
                logger.warning("Scheduler enabled but no cron configured")
                return
            
            self.scheduler.add_job(
                func=self.run_backup,
                trigger=trigger,
                id='backup_devices',
                name='Backup all devices',
                replace_existing=True
            )
            
            # Start scheduler
            self.scheduler.start()
            logger.info(f"Scheduler started with {schedule_desc}")
    
    def start(self):
        """Start the scheduler"""
        if not self.scheduler.running:
            self.scheduler.start()
            logger.info("Scheduler started")
    
    def stop(self):
        """Stop the scheduler"""
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
            logger.info("Scheduler stopped")
    
    def sync_devices(self):
        """Sync devices from all input sources to database"""
        logger.info("Syncing devices from input sources...")
        self.last_run = datetime.now()
        
        try:
            all_devices = []
            
            # Load devices from all input sources
            for source in self.config.input:
                try:
                    input_module = self.plugin_manager.load_input_module(
                        source['type'],
                        source['config']
                    )
                    devices = input_module.get_devices()
                    all_devices.extend(devices)
                    logger.info(f"Loaded {len(devices)} devices from {source['type']}")
                    
                except Exception as e:
                    logger.error(f"Failed to load devices from {source['type']}: {e}")
            
            # Update database
            if all_devices:
                self.database.upsert_devices(all_devices)
                logger.info(f"Synced {len(all_devices)} devices to database")
            
            # Remove stale devices (not seen in 24h)
            self.database.remove_stale_devices(hours=24)
            
        except Exception as e:
            logger.error(f"Device sync failed: {e}")
    
    def _backup_single_device(self, device, output_modules):
        """Backup a single device"""
        try:
            # Get device model
            model = self.plugin_manager.get_device_model(device.device_type)
            
            # Backup device
            config = self.engine.backup_device(device, model)
            
            if config:
                # Save to all output destinations
                for output_module in output_modules:
                    try:
                        output_module.save_backup(device, config)
                    except Exception as e:
                        logger.error(f"Failed to save backup for {device.name} to {type(output_module).__name__}: {e}")
                
                logger.info(f"Backup successful for {device.name}")
                return (device.name,True,None)  # Return device name on success
            else:
                logger.warning(f"No config retrieved for {device.name}")
                return (device.name, False, f"No config retrieved for {device.name}")
                
        except Exception as e:
            error_msg = traceback.format_exc() 
            logger.error(f"Backup failed for {device.name}: {error_msg}")
            return (device.name, False, str(error_msg))
    
    def run_backup(self, job_id: Optional[str] = None):
        """Execute backup of all devices from input sources"""
        logger.info("Starting backup run...")
        self.last_run = datetime.now()
        tracker = JobTracker()
        if job_id is None:
            job_id = tracker.create(total=0)
        
        try:
            # Load devices from all input sources
            all_devices = []
            alerts = []  # (device, problem) pairs that aren't backup failures, sent in the same email
            for source in self.config.input:
                try:
                    input_module = self.plugin_manager.load_input_module(
                        source['type'],
                        source['config']
                    )
                    devices = input_module.get_devices()
                    # Same IP from two inputs (e.g. netbox + scan): keep the first one, as inputs are ordered
                    known_hosts = {d.host for d in all_devices}
                    all_devices.extend(d for d in devices if d.host not in known_hosts)
                    for name, host, detail in getattr(input_module, 'unknown', []):
                        alerts.append((f"{name} ({host})", f"UNKNOWN MODEL, not backed up: {detail}"))
                    logger.info(f"Loaded {len(devices)} devices from {source['type']}")

                except Exception as e:
                    logger.error(f"Failed to load devices from {source['type']}: {e}")
                    alerts.append((f"input '{source['type']}'", f"INPUT FAILED: {traceback.format_exc()}"))

            # Devices seen in previous runs but not returned now (switched off, SNMP down, renamed...)
            current_names = {d.name for d in all_devices}
            for d in self.database.get_all_devices():
                if d.name not in current_names:
                    alerts.append((f"{d.name} ({d.host})", f"NOT FOUND anymore, last seen {d.last_backup}"))
            # Stop reporting missing devices after a while (decommissioned): they get dropped from the database
            self.database.remove_stale_devices(hours=24 * self.config.get('missing_forget_days', 7))

            if not all_devices:
                logger.warning("No devices loaded from input sources")
                self._send_error_email(alerts or [("EDNA", "No devices loaded from input sources: nothing was backed up")])
                if job_id:
                    tracker.fail(job_id)
                return {'success': 0, 'failed': 0, 'total': 0}

            if job_id:
                tracker.set_total(job_id, len(all_devices))
            
            # Load output modules
            output_modules = []
            for dest in self.config.output:
                try:
                    output_module = self.plugin_manager.load_output_module(
                        dest['type'],
                        dest['config']
                    )
                    output_modules.append(output_module)
                except Exception as e:
                    logger.error(f"Failed to load output module {dest['type']}: {e}")
            
            if not output_modules:
                logger.error("No output modules loaded")
                return {'success': 0, 'failed': 0, 'total': len(all_devices)}
            
            # Backup devices in parallel
            results = {'success': 0, 'failed': 0, 'total': len(all_devices)}
            max_workers = self.config.scheduler.max_workers
            successful_devices = []
            failed_details = []
            
            # Execute backups in parallel
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                futures = {
                    executor.submit(self._backup_single_device, device=device, output_modules=output_modules): 
                    device for device in all_devices
                }
                
                for future in as_completed(futures):
                    device_name, success, error = future.result()
                    if success:
                        results['success'] += 1
                        successful_devices.append(device_name)
                    else:
                        results['failed'] += 1
                        logger.error(f"Backup run failed: {error}")
                        failed_details.append((device_name, error))
                    if job_id:
                        tracker.increment(job_id, success=success)
            
            if failed_details or alerts:
                self._send_error_email(failed_details + alerts)

            # Update database with devices and their backup timestamps
            self.database.upsert_devices(all_devices)
            logger.info(f"Updated {len(all_devices)} devices in database")
            
            if job_id:
                tracker.complete(job_id)
            logger.info(f"Backup run completed: {results}")
            return results

        except Exception as e:
            logger.error(f"Backup run failed: {e}")
            if job_id:
                tracker.fail(job_id)
            return {'success': 0, 'failed': 0, 'total': 0}
    
    def _send_error_email(self, details):
        smtp_conf = self.config.get("smtp", {})
        if not smtp_conf:
            return
        
        subject = f"[BACKUP ALERT] EDNA reported {len(details)} problem(s)"

        body = "EDNA reported the following problems during network backup:\n\n"
        body += "\n".join(f"- {name}: {stack.strip().splitlines()[-1] if stack.strip() else ''}" for name, stack in details)
        body += "\n\nFull details in the attached errors.html."

        html_table = "<h2>Errors detail</h2><table border='1' style='border-collapse: collapse; font-family: monospace;'>"
        html_table += "<tr style='background: #eee;'><th>Device</th><th>Stack Trace</th></tr>"

        for name, stack in details:
            html_table += f"<tr><td><b>{escape(name)}</b></td><td><pre style='font-size: 11px;'>{escape(stack)}</pre></td></tr>"
        html_table += "</table>"

        # Creazione del messaggio MIME
        message = MIMEMultipart()
        message["From"] = smtp_conf.get("sender", "edna@metalsistem.com")
        message["To"] = ", ".join(smtp_conf.get("receivers", []))
        message["Subject"] = subject
        message.attach(MIMEText(body, "plain"))

        # Allegato
        part = MIMEBase("application", "octet-stream")
        part.set_payload(html_table.encode("utf-8"))
        encoders.encode_base64(part)
        part.add_header("Content-Disposition", "attachment; filename=errors.html")
        message.attach(part)

        try:
            
            # Connessione al server
            server = smtplib.SMTP(smtp_conf.get("server"), smtp_conf.get("port"))
            if smtp_conf.get("starttls", False):
                server.starttls()  # Avvia la crittografia TLS
            if smtp_conf.get("user", "") and smtp_conf.get("password", ""):
                server.login(smtp_conf.get("user", ""), smtp_conf.get("password", ""))
            
            # Invio
            server.send_message(message)
            server.quit()
            
        except Exception as e:
            logger.error(f"Error during SMTP send: {e}")

    def get_status(self):
        """Get scheduler status"""
        next_run = None
        if self.scheduler.running:
            job = self.scheduler.get_job('backup_devices')
            if job and job.next_run_time:
                next_run = job.next_run_time.isoformat()
        
        return {
            'is_running': self.scheduler.running,
            'last_run': self.last_run.isoformat() if self.last_run else None,
            'next_run': next_run,
            'cron': self.config.scheduler.cron
        }
