# AI Weather Agent (terminal + email)

## Setup (Windows)
1. Right-click `WeatherAgent.zip` > **Extract All**.
2. VS Code > **File > Open Folder** > choose the `WeatherAgent` folder that contains `agent.py`.
3. **Terminal > New Terminal** (PowerShell). Install [Python 3.10+](https://www.python.org/downloads/) first if needed (tick "Add to PATH").
4. Run:
```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
code .env
```
`.env` must sit **next to `agent.py`** (not `.env.txt`). Never share or commit it.

## Groq key and model
- Create a key at https://console.groq.com/keys and put it in `GROQ_API_KEY`.
- `GROQ_MODEL=openai/gpt-oss-20b` is the default. Check https://console.groq.com/docs/models, as Groq retires models. `openai/gpt-oss-120b` is an alternative. Free-tier rate limits apply.

## Weather key
None needed. [Open-Meteo](https://open-meteo.com/en/terms) is free for non-commercial use within its limits.

## Gmail
1. Create a **new** account for the agent: https://accounts.google.com/signup
2. Turn on 2-Step Verification: https://myaccount.google.com/signinoptions/two-step-verification
3. Create an App Password: https://myaccount.google.com/apppasswords ([help](https://support.google.com/accounts/answer/185833)).
4. In `.env`: `EMAIL_ADDRESS` = agent's address, `EMAIL_APP_PASSWORD` = the 16-character code, `AUTHORIZED_EMAIL` = **your personal** address (must differ from the agent's).

Your normal password signs you in to Google. An App Password is a separate, revocable code for one app. Never put your normal password in `.env`. App Passwords may be unavailable on work/school accounts, with Advanced Protection, when 2-Step Verification uses only security keys, or on some new accounts.

## Coordinates
In [Google Maps](https://maps.google.com), right-click your spot and click the numbers to copy them (latitude first, then longitude). Put them in `DEFAULT_LATITUDE` / `DEFAULT_LONGITUDE`, or use menu option 3. If blank, the city name is looked up. A location saved with option 3 overrides `.env`.

## Run and test
```powershell
.\.venv\Scripts\python.exe agent.py
```
1. Option **2**: weather now (needs no keys).
2. Option **6**: test each connection.
3. Option **1**: `Should I carry an umbrella tomorrow?`
4. First schedule, option 1: `Send me the weather every morning at 7 AM` (emailed to the first authorized address if email is set up, else printed here).
5. Option **7**, then from your authorized address email the agent, body: `Tell me today's weather`. A reply should arrive in about a minute.

Other examples: `Send today's weather to my email`, `Send me tomorrow's weather tonight at 8 PM`, `Weather for coordinates 11.0168, 76.9558`, `Show my active schedules`, `Cancel my weather schedule`.

**Keep the computer awake and `agent.py` running**, or scheduled reports will not run. Schedules are restored on restart. A one-time report more than 1 hour overdue is dropped; missed daily runs are not sent later. A failed send is logged, not retried.

## How it works
```
Terminal / Email -> Groq parses to JSON -> validate -> coordinates
 -> now, or SQLite + APScheduler -> Open-Meteo + IMD page -> advice -> terminal / SMTP
```
- **AI agent:** software that turns a goal in plain language into actions.
- **Orchestrator:** `handle_structured()` (and `handle()` for text) runs the steps above in order.
- **Groq:** an LLM returns structured JSON; Python validates it before acting. It also writes a short summary.
- **Requests + BeautifulSoup4:** Requests downloads the India Meteorological Department (IMD) city page; BeautifulSoup reads its HTML table and gets the official forecast as a second opinion when fresh and nearby.
- **Open-Meteo API:** takes latitude/longitude and returns JSON. This is the main data source.
- **APScheduler** runs jobs at set times; **SQLite** (`weather.db`, created automatically) stores them.
- **IMAP** reads incoming mail; **SMTP** (with STARTTLS) sends structured HTML + plain-text (`multipart/alternative`) emails.
- **`.env`** keeps secrets out of the code.

## Limitations
- **IMD scraping is unverified live.** The page address contains "test", and the copy checked while building was old. If it is more than a day old, unreachable or changed, the terminal logs it and emails omit IMD clutter to use Open-Meteo cleanly. It works only within about 30 km of the configured station. IMD's disclaimer page does not mention automated access, so check their terms; to disable, set `IMD_STATION=0,0`.
- Forecasts cover today and tomorrow. Schedules are one-time or daily.
- A clarification question needs you to resend the full instruction.
- With Gmail IMAP, mail must pass DMARC (normal for Gmail senders).
- Each instruction and report uses Groq calls; advice is guidance, not an official warning.
