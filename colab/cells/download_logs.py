# In Colab, inspect view's localhost server isn't reachable from your browser.
import os, shutil
from google.colab import files

log_dir = "logs"
if not os.path.isdir(log_dir) or not os.listdir(log_dir):
    raise SystemExit("No logs in ./logs yet — run an eval cell above first, then re-run this.")
shutil.make_archive("inspect_logs", "zip", log_dir)
files.download("inspect_logs.zip")
