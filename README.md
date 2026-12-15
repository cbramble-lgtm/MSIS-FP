# TMHNA Work Zone: Forkcast + ProdTogo

**AI demand forecasting and AI production scheduling for Toyota Material Handling North America (class prototype)**

IU MSIS X501 final project, Team 9: Bramblett, Dewey, Gahra. One portal styled like SAP Build Work Zone with two
Fiori style apps on the same data: **Forkcast** (Armeet Gahra's use case) and **ProdTogo** (Cole Bramblett's use case).

> Class prototype. Every order, dealer, part, supplier and number in it is made up. It is not a TMHNA or SAP
> product and it does not connect to any real system.

![Work Zone home](docs/screenshots/02_home.png)

## How the two apps connect

1. Dealers send their own forecast. Today that number is the plan.
2. **Forkcast** makes a second forecast for each truck (8FGCU25, 8FGU25, 8FG35U, 8FBE20U, 8FBC25U, 4260, the same trucks ProdTogo seats)
   and shows the factors that make it differ: dealer track record, open quotes in Quote Connect, order trend,
   holiday weeks and a market signal. The factors add up exactly to the gap.
3. A **demand planner** clicks **Use Forkcast** or **Keep SAP forecast** for each truck. That writes the plan
   (planned independent requirements, simulated API call) for Dec 21 to Apr 4.
4. **ProdTogo** seats booked dealer orders first (make to order). The plan holds seats for what is not booked yet,
   only after the 7 day freeze. **Orders to plan** shows which forecast each truck uses.

## Instant Quote, customer side

`/quote` is the customer view on a dealer website. It is public (no sign in) and sits outside Work Zone. Prices stay
hidden until a truck is in the cart, and the quote is an AI price range built from SAP pricing, the dealer's deal
history and location, and internal data. Build windows come live from ProdTogo's public API. The sign in page links to it.

## What each role sees

The sign in picker shows the four demo accounts in demo order. Click your name in the top bar to switch accounts without signing out.

Every role sees both apps on the Work Zone home. What changes is the access, shown as a "Your access" badge on each
tile and in the role menu in the app bar.

| Account | Person | Role | Forkcast | ProdTogo |
|---|---|---|---|---|
| `demand` | Riley Park | Demand planner | Decide (Use Forkcast or Keep SAP) | View |
| `planner` | Jordan Ellis | Production planner | View | Draft and edit, scenarios |
| `manager` | Sam Rivera | Plant operations manager | View | Approve and release |
| `linelead` | Taylor Brooks | Line lead | View | View, Yes Go on the line screen |

Sign in with the simulated Microsoft Entra ID button and pick an account (no password). Use a private browser
window to be two people at once.

## Run it on Windows

You need Python 3.10 or newer.

1. Unzip the folder and open the `prodtogo` folder that has `app.py` in it.
2. Click the address bar, type `powershell`, and press Enter.
3. Paste these lines one at a time:

   ```
   python -m venv .venv
   .venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   python build_db.py
   python app.py
   ```

4. Open http://127.0.0.1:5000, click **Sign in with Microsoft Entra ID** (simulated) and pick a demo account.

If line 2 says running scripts is disabled, paste `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` and try again.

## Run it on Mac or Linux

```
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python build_db.py
python app.py
```

## A demo path

1. `demand`: open **Forkcast**, then **8FBE20U**. SAP forecast 156 vs Forkcast 177. The factors show why
   (Summit's open quote, order trend, holiday weeks). Click **Use Forkcast**, then **See it in ProdTogo**.
2. `planner`: **ProdTogo**, **New AI draft**, keep the battery delay, **Make 3 drafts**, open the AI pick.
   Click a seat, then **What could go in this seat?** and try a change. Click **Save changes**, then
   **Submit for sign off**.
3. `manager`: sign off is blocked by trucks short of batteries. Click **See options** on the part, or
   **Apply all AI swaps** with a reason. Override any rule flag with a reason.
4. `manager2`: **Sign off**, then **Release to the line**.
5. `linelead`: **Yes Go** on the line screen.

To start over at any time, stop the app and run `python build_db.py` again.

## Put it on GitHub

Create an empty repository on GitHub (no README), then in this folder run:

```
git init
git add .
git commit -m "ProdTogo prototype"
git branch -M main
git remote add origin https://github.com/YOUR-USERNAME/prodtogo.git
git push -u origin main
```

`prodtogo.db` is in `.gitignore`. Anyone who clones the repo runs `python build_db.py` to make their own.

## Put it online with Render (free)

GitHub stores the code. Render runs it and gives a public link.

1. Push this folder to your GitHub repo (see above).
2. Go to https://dashboard.render.com and sign in with GitHub.
3. Click **New** then **Blueprint**, pick the repo, and click **Apply**. Render reads `render.yaml`.
4. Wait for the first deploy (a few minutes). The link looks like `https://prodtogo.onrender.com`.
   Instant Quote is at `/quote` on the same link.

Notes:
- The free plan sleeps after about 15 minutes without visits. The first load after that takes about 30 seconds,
  so open the link a minute before presenting.
- Every start rebuilds the demo data, so a restart gives a clean demo. Changes made during a demo are not kept.
- Every push to GitHub redeploys the app automatically.

## Run the tests

```
python -m pytest
```

58 tests cover roles and segregation of duties, the Forkcast decision and the hand off to ProdTogo, the month view,
staged edits, the freeze, the parts check, sign off and release, the planning agent, the shortage trace and the
build window API. They use their own copy of the database.

## Tech stack: prototype vs production target

Production targets follow TMHNA's written answers (Dec 13 2026).

| Layer | Prototype | Production target |
|---|---|---|
| Front door | Work Zone style home | SAP Build Work Zone with Fiori style apps. Joule as the front door, Copilot in Teams reaches SAP through the Joule link |
| Apps | Flask, Jinja | CAP apps on SAP BTP |
| AI model | `agent.py`, a keyword stand-in so the demo runs offline | Azure OpenAI through SAP Generative AI Hub on AI Core (AI Units), swappable. Agents move to Joule Studio later |
| Forecast | `forkcast.py` | Forkcast service on BTP, plan written as PIRs |
| Solver | `scheduler.py` | ProdTogo's own solver on BTP, planned orders written through released SAP APIs. PP/DS can take over after the S/4HANA move |
| Data | SQLite | SAP HANA Cloud, including the knowledge graph |
| Integration | `integrations.py` | Integration Suite as the hub, Cloud Connector to the AS/400 MES, released APIs only |
| ERP | SQLite | Customized ECC (TMH, Raymond) first; target S/4HANA Public Cloud with THD as the template |
| Identity | demo accounts | Entra ID SSO with MFA, SAP Cloud Identity Services, role collections |

Any AI tool needs approval from Legal, IT and the AI Empowered Group.

## Settings

| Environment variable | Default | What it does |
|---|---|---|
| `PRODTOGO_DEMO_PASSWORD` | `prodtogo` | Password for every demo user, used by `build_db.py` |
| `PRODTOGO_DB` | `prodtogo.db` | Database file |
| `PRODTOGO_TODAY` | `2026-12-14` | The app's "today", so the sample data always lines up |
| `PRODTOGO_SECRET_KEY` | random each start | Session key |
| `PORT` | `5000` | Port for `python app.py` |

## Sources for the scenario

Facts about TMHNA come from the case materials, TMHNA's written answers and what TMHNA staff told us at the Columbus
site visit (December 2026): the seat style scheduling grid, the 7 day spec change window, the AS/400 line screens
with a "Yes Go" confirm, and part shortages as the top line delay. Site visit points are what we were told, not
independently confirmed. Fonts: DM Sans and DM Mono from Google Fonts.
