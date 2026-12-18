# Code signing policy

Planned: free code signing provided by [SignPath.io](https://signpath.io), certificate by [SignPath Foundation](https://signpath.org).

*Status: being set up – the application to SignPath Foundation is still to be submitted. Until it is approved, releases are unsigned and come with SHA-256 checksums.*

- **Signed files:** `ARK_Server_Studio.exe` in the release ZIP (`ARK-Server-Studio-<version>-windows.zip`).
- **Build:** every signed release is built by GitLab CI from this repository (`.gitlab-ci.yml`, `pkg/build.bat`). Locally built files are never signed.
- **Team:** Patrik (SpawnItems) – author, reviewer and approver. Every signing request is approved by hand.
- **Privacy:** the program sends no telemetry. The web UI listens on `127.0.0.1` only. The app connects to the internet only for what you use: SteamCMD and the Steam build check, CurseForge mod info, your public IP and the ARK server-list check (Doctor), and Discord webhooks you set up yourself.
- **System changes:** the app runs without admin rights. Admin rights (one UAC prompt) are requested only when you ask for a Windows firewall rule for your game port. "Start with Windows" uses an entry under `HKCU\...\Run` that the app removes when you switch it off. ARK server files go to the folder you choose. App data lives in `%LOCALAPPDATA%\SpawnItemsArkServerStudio` (or next to the exe in portable mode).
