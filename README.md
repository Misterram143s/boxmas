# Boxmas

A personal agent for your **Box** account that runs on a [Fly.io Sprite](https://fly.io/docs/sprites/)
and reaches Box through a **Sprites connector**, so the Box credential never exists on
the machine the agent runs on.

Built for Fly.io Hack-mas 2026 (Box partner prize).

## What it does

Point it at a Box folder and give it a goal. It plans, acts and reports:

1. **plan** - takes the goal and the folder
2. **connector** - asks the Sprite which Box gateway it may use (`/v1/gateway/list`)
3. **list** - lists the folder through the connector
4. **read** - downloads each text file through the connector
5. **analyse** - finds dates, deadlines and action lines, and files with identical content
6. **brief** - writes a markdown brief
7. **file back** - uploads the brief into the same Box folder through the connector
8. **verify** - re-lists the folder and confirms the brief is there

Every step is shown in the page as it happens, with the time and what it touched.

There is **no language model** in this agent. Every judgement is a rule in `analyse()`, so the
brief can only quote dates and action lines that are really in your files. That is the point:
a personal agent that files work back into your Box should not be able to invent a deadline.

It cannot delete, move or share anything, because the Box connector does not forward those
calls. Box requires `root_readwrite` even for downloads, so the gateway is given the smallest
permission Box offers and Boxmas uses it for reading files, creating one folder and uploading
one brief.

## Run it

```
python3 app.py
```

Listens on `:8080`. `GET /` is the page, `GET /healthz` shows which Box gateway the Sprite can
see, `POST /api/run` starts a run, `POST /api/ask` searches the folder's text, `POST /api/seed`
creates a small demo folder through the connector.

Environment:

| variable | meaning |
| --- | --- |
| `BOXMAS_PORT` | port, default 8080 |
| `BOXMAS_GATEWAY` | override the gateway base URL (testing only) |
| `BOXMAS_UPLOAD_PATH` | override the Box upload path, default `/2.0/files/content` |

## Deploy

`./deploy.sh` creates the Sprite, writes the app into it, registers the `http` service on port
8080 and makes the URL public. It needs an organization token with Sprites access and the org
slug.

Then in the Fly dashboard, **Sprites -> Connectors -> Add connection -> Box**, approve access,
and set the access policy so only this Sprite may use the connector (name prefix `boxmas`).
A connector with no access policy denies every Sprite.

## Tested without Box

`mock_gateway.py` is a local stand-in for the Sprites Box gateway. Run it on port 9001 and start
Boxmas with `BOXMAS_GATEWAY=http://127.0.0.1:9001/v1/gateway/box/conn1` to exercise the whole
flow - seed, run, brief, upload, verify - with no Box account.

## Licence

MIT.
