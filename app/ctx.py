"""Shared service registry. Filled in by main.py so modules can reach each other without import cycles."""
import threading

cfg = None          # config.ConfigStore
alerts = None       # alerts.AlertManager
net = None          # netmon.NetMonitor
usb = None          # usbmgr.Usb
recorders = None    # recorder.RecorderManager
preparer = None     # pipeline.Preparer
uploader = None     # uploader.Uploader
auth = None         # auth.Auth (panel password + login sessions)
shutting_down = threading.Event()
started_at = None
