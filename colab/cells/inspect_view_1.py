# In Colab, inspect view's localhost server isn't reachable from your browser.
# Download the logs, then run `inspect view --log-dir ./logs` on your own machine.
import os, shutil
from google.colab import files

if not os.path.isdir("./logs") or not os.listdir("./logs"):
    raise SystemExit("No logs yet — run an eval cell above first, then re-run this.")
shutil.make_archive("inspect_logs", "zip", "./logs")
files.download("inspect_logs.zip")
