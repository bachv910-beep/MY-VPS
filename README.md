# Cloud Termux

Browser terminal (tmux) with a file manager: upload, unzip, rename, new file/folder, edit, zip, download.

## Run locally (Termux)
    pkg install python tmux
    python cloud_termux.py
Open http://localhost:8080

## Deploy on Render (free)
1. Push these files to a GitHub repo.
2. Render -> New -> Web Service -> pick the repo -> Language: Docker -> Instance type: Free.
3. Deploy. Open the URL.
4. Optional: UptimeRobot monitor on https://YOUR-URL/health every 5 minutes (keeps it awake).

## Notes
- There is no login by default: anyone with the URL gets a shell. To lock it, add the env var APP_PASSWORD
  (the browser will then ask for a password; any username works).
- Free plans have temporary disk: files and tmux sessions are lost on restart/redeploy.
- Vercel is not suitable (short-lived functions, no permanent processes).
