"""A program that runs until it is killed.

usage: python -m debugpy --listen 127.0.0.1:PORT target.py READY_FILE

Once it runs, it writes its PID to READY_FILE. debugpy.listen() has returned by
then, so the adapter is listening, and the caller can tell without connecting
to the port.
"""

import os
import sys
import time

ready = sys.argv[1]
with open(ready + ".tmp", "w") as f:
    f.write(str(os.getpid()))
os.replace(ready + ".tmp", ready)

while True:
    time.sleep(0.1)
