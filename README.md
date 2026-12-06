# BrewSignal

![CI](https://github.com/machug/brewsignal/actions/workflows/ci.yml/badge.svg) [![Version](https://img.shields.io/github/v/release/machug/brewsignal?label=version)](https://github.com/machug/brewsignal/releases/latest) ![Python](https://img.shields.io/badge/python-3.11+-blue) ![License](https://img.shields.io/badge/license-MIT-green)

A self-hosted brewing app for Raspberry Pi. It watches your fermentation, runs your fermentation fridge, and has an AI brewing assistant that can design a recipe from a description or research a commercial beer and write a clone recipe for it.

Works with Tilt, Tilt Pro, RAPT Pill, iSpindel and GravityMon hydrometers.

## What makes it different

### Clone a beer you love

Name a commercial beer. The assistant researches it, then writes a recipe you can brew.

- **Searches the web** for the brewery's own description, interviews, reviews and published clone recipes (Tavily search).
- **Reads the pages it finds** as clean text, including tables and any embedded recipe data.
- **Watches the video for you.** Paste a YouTube link to a brewery interview or a brew-day video and it reads the captions.
- **Tunes the numbers.** A preview tool calculates OG, FG, ABV, IBU and colour for a draft recipe. The assistant adjusts the draft until its numbers match the source beer.
- **Saves a real recipe.** You see the calculated stats next to the source beer's targets, and approve the save. The recipe opens in the recipe editor like any other.

### Design a recipe by describing it

"A hazy pale ale around 5.5% with the hops I have in stock." The assistant builds the recipe from:

- the BJCP style guidelines,
- a yeast library of 449 strains, plus hop and fermentable reference libraries,
- your own hop and yeast inventory and your equipment profiles.

It can also edit an existing recipe in place. It lists each change in plain words, with the stats before and after, and asks you to approve it.

### An AI recipe review that you can track

AI Review scores a saved recipe against its style with a fixed checklist, so scores stay consistent from one review to the next. Reviews run from the recipe page or by the assistant are saved with their score, so you can see how each change moved it.

### A fermentation that watches itself

- **Ready to cold crash** - tells you when gravity has held at the expected FG for 48 hours, and waits for any planned dry hop and diacetyl rest first.
- **Dry hop reminder** - tells you when gravity reaches the dry hop point, with the hops and amounts from the recipe.
- **Automatic diacetyl rest** - raises the fridge target near the end of fermentation, one time, and never during a cold crash.
- **Predicted final gravity and time to finish** - from a curve fit guided by the recipe FG and the yeast's attenuation.
- **Alerts on your phone** - stalled fermentation, temperature out of range or rising fast, sensor offline, low battery, heater or cooler on too long.

## Quick Install (Raspberry Pi)

```bash
git clone https://github.com/machug/brewsignal.git
cd brewsignal
sudo ./deploy/install.sh
```

The script installs BrewSignal to `/opt/brewsignal` as a systemd service and builds the frontend. Open `http://<raspberry-pi-ip>:8080`.

To use the assistant, open **System** → **AI Brewing Assistant** and add an API key (see [AI Brewing Assistant](#ai-brewing-assistant)).

### Requirements

- Raspberry Pi 3B+ or newer
- Python 3.11+
- Raspberry Pi OS with a `pi` user (the install script runs the service as `pi`)
- Node.js 22.12+ (or 24+) with npm 8+, to build the frontend. Install it before you run the install script. Raspberry Pi OS Bookworm ships Node 18, so install Node 22 from [NodeSource](https://github.com/nodesource/distributions). The script checks this first and stops without changing anything if Node is too old.
- Bluetooth (built-in or USB) for Tilt and RAPT Pill

## Features

**Monitoring**
- Live gravity and temperature over WebSocket
- Charts with 1H/6H/24H/7D/30D/All ranges, filtered gravity and temperature lines, and heating and cooling bands
- Gravity as SG, Plato or Brix; temperature as °C or °F
- Calibration per device
- Readings are kept permanently; export to CSV

**Temperature control** (through Home Assistant)
- Heater, cooler, or both, per batch
- Hysteresis control; heater and cooler never run together
- Safety cut-outs: stale sensor, heater on too long, cooler not cooling
- Manual override per device

**Batches**
- Lifecycle: Planning → Brewing → Fermenting → Conditioning → Completed → Archived
- Brew day timer, chilling progress and checklist
- Guided tasting notes and batch reflections
- Soft delete and restore

**Recipes**
- Import BeerXML, BeerJSON, Brewfather JSON and BrewSignal files
- Export to Brewfather from the recipe page; BeerJSON and BrewSignal v2 export through the API
- OG, FG, ABV, IBU and colour calculated by the server on every read, with whirlpool hop-stand IBU
- Scale a recipe to a vessel preset (Grainfather, BrewZilla, Braumeister, corny keg) or any size
- Warnings when a recipe does not fit your equipment
- Water profiles and salt additions

**Inventory and libraries**
- Hop, yeast and equipment inventory; paste a hop list into the assistant to update stock
- Yeast, hop, fermentable and BJCP style libraries

**Integrations**
- Home Assistant: ambient sensors, heater and cooler switches
- MQTT auto-discovery: batch gravity, temperature, ABV and status appear as Home Assistant sensors
- Phone and browser push notifications
- Weather forecast alerts

**Interface**
- Light and dark theme
- Works on phone, tablet and desktop

## AI Brewing Assistant

### Setup

Open **System** → **AI Brewing Assistant** and turn on **Enable AI Assistant**:

1. **Provider** - OpenRouter, OpenAI, Google AI, Groq, DeepSeek or Ollama (local). Choose OpenRouter for Anthropic Claude models. The assistant needs a model that can call tools on every message. The Ollama list offers only models that can (default `qwen2.5:3b`); run `ollama pull qwen2.5:3b` on the Ollama machine before the first chat.
2. **API Key** - stored in the database. `GET /api/config` returns it masked.
3. **Model** - the OpenRouter list comes from its live catalogue.
4. **Web search API key (Tavily)** (optional) - turns on web search for beer cloning.

The assistant runs on Pydantic AI and talks to each provider through its OpenAI-compatible API. Prompt caching is on for Claude models through OpenRouter, which cuts the cost of long chats.

On a Pi with a Hailo AI HAT, the **Local Lite LLM** switch runs small background jobs (chat titles) on Hailo-Ollama.

### What it can see and do

| Area | Tools |
|------|-------|
| Recipes | Read, preview, save and edit recipes; review a recipe |
| Research | Web search (Tavily), read web pages, read YouTube captions |
| Reference | Yeast strains, BJCP styles, hop varieties, fermentables |
| Your brewery | Hop inventory (stock updates need your approval), yeast inventory (read-only), equipment profiles |
| Fermentation | Active batches, status, history and predictions, temperature control state, ambient conditions |
| Tasting | Guided tasting sessions, tasting notes, batch reflections |
| Memory | Saved brewing learnings, search of past chats; manage everything it remembers under **System** → **AI Brewing Assistant** → **Manage memory** |

### Safety

- The assistant opens a link on its own only if it came from your message or a search result. For any other link it shows the full address and asks first. YouTube links are the exception: it reads the captions of any YouTube video without asking.
- It cannot fetch addresses on your home network (the Pi, Home Assistant, the router).
- Images in its replies are shown as links, not loaded automatically.

## Supported Hydrometers

| Device | Connection |
|--------|------------|
| Tilt and Tilt Pro | Bluetooth |
| RAPT Pill | Bluetooth |
| iSpindel | HTTP POST to `/api/ingest/ispindel` |
| GravityMon | HTTP POST to `/api/ingest/gravitymon` (or `/api/ingest/ispindel`; the extended format is detected) |

New devices appear on **System** → **Paired devices**, under **Detected Devices**. Pair a device, then assign it to a Fermenting or Conditioning batch whose readings are not paused, to save and chart its readings. Until then, iSpindel and GravityMon posts get an HTTP 400 reply, even though the device is registered.

## Batch Management

### Statuses

- **Planning** and **Brewing** - a device can be assigned and its live readings show, but readings are not saved. The batch follows the recipe's numbers live. A Planning batch with a device, a cooler and a target runs the cooler (not the heater) to chill wort before pitching.
- **Fermenting** - readings are saved and temperature control runs. The batch keeps the recipe's expected OG and FG from when it started, so later recipe edits do not move its OG and FG based alerts or predictions. Dry hop reminders still follow the recipe's current hops. If the batch has no yeast of its own, yeast temperature alerts and predictions also use the recipe's current yeast.
- **Conditioning** - readings are still saved and temperature control still runs.
- **Completed** and **Archived** - readings are no longer saved and temperature control stops.

### Deleting

- **Soft delete** hides a batch and keeps its readings. Restore it from the Deleted tab.
- **Hard delete** removes the batch and its readings. It cannot be undone.
- **System** → **Maintenance** finds and cleans up readings of deleted batches, with a preview first.

## Temperature Control

Set a heater and/or cooler switch from Home Assistant on each batch, with a target temperature (required) and hysteresis.

- Heater turns ON at `target - hysteresis` and OFF at `target`.
- Cooler turns ON at `target + hysteresis` and OFF at `target`.
- Heater and cooler never run at the same time, and each waits 5 minutes between switches.
- If the wort reading is too old (15 minutes for a Tilt, 45 minutes for RAPT Pill, iSpindel and GravityMon), both switch off and an alert is raised.
- The heater is limited to 4 hours on. The cooler switches off if it runs 6 hours without cooling the wort, or after 72 hours.
- Two active batches cannot share a heater, cooler or hydrometer.

## Fermentation Analytics

Each device has its own pipeline, reset for each new batch:

- **Kalman filter** - smooths gravity and temperature using a noise profile per device type (measured on a Tilt, assumed for the others). One bubble spike is held back; three readings in a row that agree count as a real change.
- **Anomaly detection** - flags a sudden step in gravity (a dry hop, or a moved hydrometer).
- **Stall detection** - gravity stopped falling while still well above the expected FG.
- **Predictions** - final gravity and hours remaining. Early on the prediction starts from the recipe FG, bounded by the yeast's attenuation; once fermentation slows, the readings decide.

## Configuration

### Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `SCANNER_MOCK` | Simulated readings for development | `false` |
| `SCANNER_FILES_PATH` | Read TiltPi JSON files (legacy) | - |
| `SCANNER_RELAY_HOST` | Relay readings from a remote TiltPi | - |

Most other settings are on the **System** page. Advanced overrides, such as temperature-control safety limits (`BREWSIGNAL_*`) and ML tuning (`TILT_ML_*`), are environment variables.

### Push Notifications

Open BrewSignal from an HTTPS address (for example through Tailscale), add it to the Home Screen (needed on iPhone), then go to **System** → **Notifications** and press **Enable notifications on this device**.

## API

Interactive API documentation:

- Swagger: `http://<raspberry-pi-ip>:8080/docs`
- Scalar: `http://<raspberry-pi-ip>:8080/scalar`

Main groups: `/api/devices`, `/api/ingest`, `/api/batches`, `/api/recipes`, `/api/control`, `/api/chat`, `/api/memory`, `/api/push`, `/api/config`, `/api/system`. Live readings stream on `/ws`. `/log.csv` exports all readings.

Recipes use BeerJSON 1.0. `POST /api/recipes/calculate` works out the stats for ingredients that are not saved yet. The BrewSignal v2 format is described in [docs/recipe-format-v2-design.md](docs/recipe-format-v2-design.md).

## Development

```bash
# Backend (FastAPI)
uv sync --locked --extra dev
uv run uvicorn backend.main:app --reload --host 0.0.0.0 --port 8080

# Frontend (SvelteKit)
cd frontend
npm install
npm run dev
```

Build the frontend for the Pi (outputs to `backend/static/`):

```bash
cd frontend
npm run build:pi
```

## Tech Stack

- **Backend**: FastAPI, SQLAlchemy 2.0 (async), SQLite, Bleak (BLE), Pydantic AI
- **Frontend**: SvelteKit 2, Svelte 5, Tailwind CSS v4, uPlot, Vercel AI SDK
- **Deployment**: systemd, uvicorn

## Changelog

See [CHANGELOG.md](CHANGELOG.md).

## License

MIT

## Acknowledgments

- [Tilt Hydrometer](https://tilthydrometer.com/) for the hardware
- [TiltPi](https://github.com/baronbrew/TiltPi) for inspiration
- [iSpindel](https://www.ispindel.de/) for the open-source WiFi hydrometer
- [GravityMon](https://github.com/mp-se/gravitymon) for extended iSpindel firmware
- [Beer Maverick](https://beermaverick.com/yeasts/) for yeast strain data
