# 60 second video script

About 155 words, so roughly 60 seconds at a normal pace. Record at 1500 px wide or more so the seat chart fits.

| Time | On screen | Say |
|---|---|---|
| 0:00 | Sign in page, then the Work Zone home | Hi, I'm Cole from Team 9. This is our TMHNA Work Zone. You sign in once with Entra ID and only see the apps your job needs. |
| 0:08 | Forkcast, 8FBE20U truck page | Forkcast puts its forecast next to the SAP forecast and shows why they differ, like Summit's open quote and the holiday dip. |
| 0:17 | Click Use Forkcast, then See it in ProdTogo | The demand planner picks one. That plan goes straight into ProdTogo. |
| 0:24 | Seat chart, month tabs | Each seat is a truck. Real orders come first, the forecast holds the open seats, and the first seven days stay frozen. |
| 0:32 | Click a seat, What could go in this seat, Try it, Save | Managers can change any seat, see what it does to the rest of the month, and nothing counts until they save. |
| 0:41 | Parts to watch, battery options | If a part might be late, they get three options checked by the solver. |
| 0:48 | manager2 signs off, Release, line screen Yes Go | A second manager signs off, then it goes to SAP and the line screen. |
| 0:55 | How it is built page | In production this runs on SAP BTP with CAP, HANA Cloud, Integration Suite and Azure OpenAI through Generative AI Hub. |

Tips: run `python build_db.py` right before recording. Open private windows signed in as `demand`, `planner`, `manager` and `manager2` ahead of time so the sign off part is quick.
