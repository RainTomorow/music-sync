import subprocess
import os

try:
    print(subprocess.check_output(['git', 'init']).decode('utf-8'))
    print(subprocess.check_output(['git', 'add', '.']).decode('utf-8'))
    print(subprocess.check_output(['git', 'commit', '-m', 'Cleaned up workspace and added README']).decode('utf-8'))
    print(subprocess.check_output(['git', 'push', 'origin', 'main']).decode('utf-8'))
except Exception as e:
    print(f"Error: {e}")
