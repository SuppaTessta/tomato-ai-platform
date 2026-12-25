# Installing it

| | For whom | Costs |
|---|---|---|
| [A free host](#a-free-host-railway) | a demo like our live link | nothing for 30 days, no card needed |
| [One server](#one-server-of-your-own) | real use | a small server |
| [The demo](../README.md#setup) | trying it on your own computer, without keys | nothing |

## A free host (Railway)

A free server has room for one small program, so there everything runs in one container: our code as one Python program
([`tomato/onebox.py`](../tomato/onebox.py)), and beside it a small Postgres and Redis ([`deploy/onebox.sh`](../deploy/onebox.sh)).
It needs about 180 MB of memory, and a disk.

1. [railway.com](https://railway.com): sign in with GitHub, **New Project**, **GitHub repo**, this repository. Railway starts it at
   once. It has no keys yet, and that is fine.
2. Click on the service, **Settings**: choose the region now, because a disk can't move later.
3. **Variables**, **Raw Editor**, and paste this with your own values. (Railway may also suggest variables that it found in
   `.env.example`. They are for a server of your own, so leave them out.)

   ```
   ANTHROPIC_API_KEY=your key
   GEMINI_API_KEY=your key
   ADMIN_TOKEN=a random text with at least 16 characters
   PORT=8080
   RAILWAY_DEPLOYMENT_DRAINING_SECONDS=15
   SELF_TEST=yes
   ```
4. Right-click on the canvas, **Volume**, connect it to the service, mount path `/data`.
5. **Settings**, **Networking**, **Generate Domain** (port 8080).
6. The **Deploy** button that has collected all these changes.

With `SELF_TEST=yes`, every model gets one small question after the start, and [the tour](../README.md#does-everything-work) runs. The
result is in the deploy log. Then remove this variable, or every start costs about a rupee.

From now on, every push to `main` is installed by itself. Two versions can't use the same disk, so the old one stops first: each push
means a short break.

**Good to know:**

- When the 30-day trial ends, choose the free plan by hand and deploy once more.
- Four example teams ask about 270 questions a day, so that the dashboard has something to show. That costs about a rupee a day.
  `EXAMPLES_PER_HOUR=0` switches them off.
- The same container runs on any host that builds a `Dockerfile`. With `DATABASE_URL` and `REDIS_URL` it uses a database and a Redis
  from elsewhere and needs no disk.

## One server of your own

A small Ubuntu 24.04 server is enough (2 GB of memory, better 4; 20 GB of disk; HTTP and HTTPS allowed in its firewall):

```bash
curl -fsSL https://raw.githubusercontent.com/SuppaTessta/tomato-ai-platform/main/deploy/setup.sh -o setup.sh && bash setup.sh
```

The script installs Docker, asks for the keys of the AI companies, makes all other secrets itself, starts everything with HTTPS,
asks every model one small question, and finally takes the tour. Run it again to install a newer version, or
`bash setup.sh keys` to enter other keys.

If Docker is there already, this is enough in the folder of this repository. It gives plain HTTP and lets no visitors in (the playground
needs `GUEST_LOGIN=true`):

```bash
cp .env.example .env                                  # two AI keys, a database password, an ADMIN_TOKEN
docker compose up -d --build
docker compose run --rm gateway python -m tomato.tools.check
```

With a domain name in `SITE_ADDRESS`, Caddy gets a certificate and serves HTTPS by itself.

**More traffic.** The gateway keeps nothing in its own memory that others must know, so several of them can work side by side. It starts
as two processes already (`--workers 2` in `docker-compose.yml`). The `trace-worker` may run more than once, too. Leave `eval-runner` and
`shadow-clerk` alone: each start makes a new key, and a second one would lock the first one out.

## Without Docker

Python 3.13, Redis, and Postgres 16 or newer with pgvector. The database user must be allowed to add extensions. All of it as one
program, with pretend AI companies:

```bash
pip install -r requirements.txt
export DATABASE_URL=postgresql://tomato:tomato@localhost:5432/tomato REDIS_URL=redis://localhost:6379/0
export MOCK_PROVIDER_ENABLED=true EVAL_HOOKS_ENABLED=true GUEST_LOGIN=true ADMIN_TOKEN=my-key-on-localhost
export CONTROL_URL=http://localhost:8000
uvicorn tomato.onebox:app --port 8000                 # http://localhost:8000
```

## Settings

[`.env.example`](../.env.example) explains the settings. These matter before strangers come:

| Setting | Why |
|---|---|
| `ADMIN_TOKEN` | nobody is an admin until you set one. A key with fewer than 16 characters opens nothing. Better: 32 random ones |
| `PLATFORM_BUDGET_INR`, `STRANGERS_DAY_INR` | the most that everybody together can spend per month, and all teams of strangers per day. 0 means no limit |
| `MOCK_PROVIDER_ENABLED=false` | no pretend companies on a real server |
| `GUEST_LOGIN`, `EVAL_HOOKS_ENABLED` | off, if this is not a public demo |

Set a spending limit at the AI companies, too. It is the last fence if ours have a hole.
