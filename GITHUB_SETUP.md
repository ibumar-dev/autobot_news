# Run the bot without your PC (free, GitHub Actions)

GitHub's servers run the bot every weekday at 07:30 (Lagos) and send the report to your Telegram. Your PC and phone can be off.

## One-time setup (about 10 minutes)
1. Create a free account at github.com and click **New repository**. Name it e.g. `ffa-bot`, choose **Private**, click Create.
2. Click **uploading an existing file**, drag in ALL files from this folder EXCEPT `.env` (never upload `.env`). Click **Commit changes**.
3. Add the schedule file: **Add file > Create new file**. In the name box type exactly:
   `.github/workflows/daily.yml`
   Open `daily_workflow.yml` from this folder in Notepad, copy everything, paste it into the editor, click **Commit changes**.
   (Skip this if your upload already created the `.github` folder.)
4. Add your secrets: repository **Settings > Secrets and variables > Actions > New repository secret**. Create two:
   - Name `TELEGRAM_BOT_TOKEN`, value: your bot token
   - Name `TELEGRAM_CHAT_ID`, value: the chat ID from your `.env` file (open it in Notepad)
5. Test: **Actions** tab > **Daily Forex Update** > **Run workflow**. Within a minute or two the report should arrive in Telegram.

## Notes
- GitHub may start scheduled runs 5-30 minutes late. That is normal.
- Scheduled runs pause if the repository has no activity for 60 days. Open the Actions tab and re-enable it, or press Run workflow once in a while.
- Change the time by editing the `cron` line (it uses UTC; Lagos = UTC+1, so 07:30 Lagos is `30 6`).
- Keep the repository **Private** and never paste the token into a file. Secrets stay hidden.
- If you use Windows Task Scheduling too, you will receive two reports. Remove one (menu option 5 in FFA_Bot.vbs).
