# Changelog

All notable changes to BrewSignal will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Fixed
- **Heaters and coolers no longer stay on when nothing controls them** - When you complete or delete a batch, change its switch, or turn off temperature control or Home Assistant, BrewSignal now turns off the switches that it turned on, and tries again every minute until they read off. This includes a heater turned on in the app that no batch uses. If an old heater does not go off, the fridge does not start against it. Chamber idle mode takes over a running fridge without a stop. This also works when you delete the last batch, but not when you delete it permanently. A switch that you turn on in Home Assistant afterwards is left alone.
- **A planned batch no longer turns off the idle fridge** - With chamber idle mode on, a planned batch whose Tilt had no fresh reading took the fridge from idle mode and turned it off. Idle mode now keeps the fridge until that reading comes in, if every batch in control waits like this and the chamber sensor has a fresh reading. The idle status shows the same, and no longer shows active while Home Assistant is off.
- **A released fridge waits 5 minutes also when the answer is lost** - When BrewSignal released the fridge and could not read the answer, chamber idle mode could start it again after 1 minute. A restart of BrewSignal in those 5 minutes still ends the wait.
- **The idle fridge stops at its target also when the heater plug is offline** - Chamber idle mode did nothing while one of the two switches could not be read, so a running fridge kept cooling below the target.
- **An offline or overridden plug no longer keeps the other one running** (F7) - While a batch cooled and its heater plug went offline, or the heater had a manual setting, the fridge did not stop at the target and could freeze the beer. It now stops at the target, and so does a heater when the fridge plug is offline or has a manual setting.
- **The idle fridge starts also when the heater plug is offline** (F7) - Chamber idle mode starts the fridge, and sends the heater an OFF if it was on. A heater still does not start while the fridge plug is offline.
- **BrewSignal checks that a switch is really off** (F8) - Home Assistant answers OK also when the plug ignores the command, so the heater could start while the fridge still ran. BrewSignal now reads the plug after each OFF. If the plug still reads on, the other device does not start, and the OFF is sent again each minute while the device is not needed. After an OFF without a clear answer, that switch waits 5 minutes before it can start again (a restart of BrewSignal ends this wait).
- **BrewSignal stops one device when heater and fridge both run** (F8) - For example after one was turned on by hand in Home Assistant. It keeps the one that the temperature or a manual setting needs. At the target both go off, if no manual setting keeps one on. A fridge that just started first runs its 5 minutes.
- **Pause also stops temperature control** (F5) - While the readings of a batch were paused, BrewSignal still used the live temperature. With the Tilt on the bench at 26 °C it started the fridge on cold beer. Now Pause turns off the heater and cooler of that batch, usually within a minute, and they stay off until 5 minutes after you press Resume and a new reading comes in. You cannot turn them on by hand in that time; a manual setting that you make after Resume starts with that reading. The batch page says so. If you forget to resume, you get an alert after 30 to 35 minutes. You also get an alert if a plug that must be off, because of a pause or an old reading, does not confirm that it is off.

## [3.0.1] - 2026-12-07

### Fixed
- **Assistant style check no longer changes recipes by itself** (tilt_ui-ykan) - The `review_recipe_style` tool had an `auto_fix` option that resized a recipe's batch volume and saved it with no approval card. The option is gone. The tool only reads now; recipe changes always go through the approval card.
- **Version shows 0.0.0 after a fresh install** (tilt_ui-8b5g) - `deploy/install.sh` did not copy the `VERSION` file when installing from a local copy of the code, so System and `/api/system/info` reported 0.0.0. It now copies it, and it stops before the running service is touched if `VERSION` is missing, not UTF-8 or blank, saying which. The app now logs a warning when `VERSION` is missing, blank or unreadable.
- **Fresh install no longer fails on Node 18** (tilt_ui-eusy) - `deploy/install.sh` no longer installs Debian's Node 18, which cannot build the frontend. It now checks for Node.js 22.12+ (or 24+) with npm 8+ before it changes anything. It checks only when the frontend will be built. If Node is missing or too old, it stops, shows what it found and links to the NodeSource install steps.
- **Anthropic provider removed** (tilt_ui-dv0f) - Choosing Anthropic directly in AI settings stopped working when LiteLLM was removed in 2.14.0, because Anthropic has no OpenAI-compatible endpoint. It is gone from the provider list, and the API rejects it with a message to use OpenRouter for Claude models. Saved Anthropic settings switch to OpenRouter on upgrade: pick a Claude model there and enter an OpenRouter key. The AI settings page now shows a save failure instead of "Saved", and chat errors show the server's message for 4xx replies.
- **Assistant memory uses the same API key rules as chat** (tilt_ui-3kn6) - Memory embeddings read the OpenAI key only from the environment and the OpenRouter key only from Settings. They now use the same key as chat: the Settings key first, then the environment. The exception is embeddings when chat uses another provider: an `OPENAI_API_KEY` in the environment is still used first there. A key change takes effect without a restart. Local and Hailo servers never get a hosted key, and a blank key counts as no key.
- **iSpindel, GravityMon and HTTP Tilt readings below 32 °C were marked invalid** (tilt_ui-vqac) - The server checked Celsius temperatures against Fahrenheit limits, so any reading arriving over HTTP (iSpindel, GravityMon, and Tilt via `/api/ingest/generic`) under 32 °C was stored as invalid. The chart summary stats and trend strip ignored those readings (the plotted line was not affected), and so did the cold crash ready alert and the automatic diacetyl rest. Readings now count when they are between 0 and 100 °C, and an iSpindel that sends Fahrenheit is converted correctly. Shortly after each start on this version, old invalid readings at 0 to 32 °C are repaired, including any an older copy of the app wrote during an update or rollback (readings without a gravity value become "uncalibrated" or "incomplete"), and old readings above 100 °C that were wrongly accepted are marked invalid.
- **Local Ollama models can use the assistant tools** (tilt_ui-4qa0) - The local model list offered models that cannot call tools (SmolLM2, Gemma 2, Phi-3, Llama 3), so the assistant could not read batches or recipes with them. The list now offers Qwen 2.5 and Llama 3.1/3.2, and the default is `qwen2.5:3b`. A saved local model that cannot call tools is reset to the default at startup. Chat titles on Ollama or Hailo use the model you chose instead of a second model you may not have pulled, and the setup steps say `ollama pull qwen2.5:3b`.
- **Cloud ingest tokens work for every account** (tilt_ui-7kt6) - The token check read only one page of 50 Supabase accounts, so valid ingest tokens of all other accounts were rejected as invalid. All pages are now read, and a Supabase outage gives a 503 "retry later" instead of a false "Invalid ingest token". Token lookups also no longer stall the server.

## [3.0.0] - 2026-11-22

### Breaking changes
Changes since 2.12.0 that can break scripts or clients that call the API directly. The app itself needs no action.
- `GET /api/config` returns AI provider keys masked as `****` plus the last 4 characters (tilt_ui-eevz.3).
- Recipes no longer store OG, FG, ABV, IBU or colour. The server works them out on every read; the old "recalculate" option is gone. Use `POST /api/recipes/calculate` for unsaved ingredients (tilt_ui-4x2f).
- The AG-UI assistant router (`/api/ag-ui/*`) was removed in 2.14.0 (tilt_ui-qzk0.3).

### Added
- **"Ready to cold crash once dry hopped" notice** (tilt_ui-8ih3) - If the recipe has a dry hop that was never marked done (for example the dry hop reminder never fired because its gravity was set below where the beer finished), the ready to cold crash notice used to wait forever with no reason shown. Now, when gravity has otherwise held for 48 hours at the expected FG, you get an info notice and a phone push: "Gravity held at 1.010 for 48 hours (expected FG 1.010), but the recipe's dry hop is not marked done." It has the "Mark dry hopped" button. Like the dry hop reminder, it stays until you press it (Dismiss All leaves it). After that, the ready to cold crash notice comes once gravity holds for 48 more hours. It also ends for good if the batch leaves fermenting or the crash starts, so warming up again later does not bring it back.
- **Start cold crash button** (tilt_ui-ifmj) - The ready to cold crash notice now has "Start cold crash" and "Not yet" buttons. "Start cold crash" opens two reminders: stop suck-back (swap the blow-off tube for a CO2 balloon, check valve or spunding valve, or keep a little CO2 pressure on; a plain airlock sucks its sanitiser into the beer), and run a forced diacetyl test. If the batch has a heater or cooler and temperature control is running, pick a crash temperature (default 2 °C, 0 to 4 °C, shown in your unit) and press "Set target and start": the target changes, which also keeps a heater off, and the notice ends. Otherwise move the fermenter somewhere cold and press "I started the crash". "Not yet" (for example if the diacetyl test smelled of butter) takes the notice down; it comes back after 48 more steady hours. Dismissing it is still final. Marking the dry hop done now also refreshes the alert list, since it can take the ready notice down.
- **Ready to cold crash waits for the diacetyl rest** (tilt_ui-n8n5) - If the batch uses the automatic diacetyl rest, the ready to cold crash notice now waits until the rest has run for 48 hours, so the yeast has time warm to clean up diacetyl. While the rest is still to come (armed, and the temperature controller will run it), the notice waits too. A rest that will never run does not hold it back: control or Home Assistant switched off or not set up, no heater or cooler, no OG or FG, gravity that settled above the rest's start point, or a target already at or above the rest temperature (the beer has been warm all along, so reaching the rest point starts no 48 hour wait). Switching the rest rule off, or lowering the target below the rest temperature after it started (for example after a clean forced diacetyl test), stops the wait. If the rest starts (raises the target) while the notice is up, the notice comes down with no warning; gravity wobbling around the rest's start point does not. The batch page's diacetyl rest badge now also counts Home Assistant's address and token, so it no longer says "waiting" when the controller cannot run.
- **"Not ready to cold crash after all" warning** (tilt_ui-y6za) - When the ready to cold crash notice goes away because gravity moved more than 2 points, you now get a warning and a phone push saying why, for example "Gravity fell 2.5 points after holding at 1.013 (now 1.010). Likely hop creep or late fermentation, which can bring diacetyl back. Do not cold crash yet: wait until gravity holds for 48 hours again." A rise gets its own message (an addition, or the hydrometer moved). It names hop creep only if the batch was dry hopped; otherwise it says late fermentation. Its numbers stay current while gravity keeps moving, with no extra push. It clears when the batch is ready again, when gravity settles flat but more than 4 points above FG (that is a stall), when you remove the FG, start the crash or the batch leaves fermenting. Changes you make yourself (FG, dry hop) take the notice down with no warning, even if gravity moved at the same time. The ready notice also ends for good when the wort (median of the last 3 readings) drops below 5 °C, so moving the fermenter into a fridge without changing the target counts as starting the crash. If the wort cools more than 4 °C below the warmest it was while the notice was up, a gravity rise is not reported: the cold makes a Tilt read high.
- **Ready to cold crash notice** (tilt_ui-v25i, tilt_ui-zwwy, tilt_ui-w2zj) - A fermenting batch now gets an info alert, "Gravity has held at 1.010 for 48 hours (expected FG 1.010). Check for diacetyl, then cold crash.", with a phone push. It needs an expected FG. It fires when, over 48 hours, gravity stayed within 2 points of the latest reading the whole time (checked in 4-hour steps, so a rise and fall back does not count), is not still falling slowly, and is no more than 4 points above that FG (flat and higher is a stall; finishing below FG still counts as done). Only valid readings count, and a gap of more than 6 hours restarts the 48 hours. A recipe dry hop not yet marked done holds it back, and so does a dry hop marked done less than 48 hours ago. If gravity moves more than 2 points after the alert (hop creep or an addition), or the FG or dry hop plan changes, the alert goes away by itself and can come back only after a new 48 hours; one stray reading cannot do this. Marking the dry hop done takes it down at once. It ends for good when you dismiss it, set a target below 5 °C or the batch leaves fermenting. It only tells you: it does not change the temperature.
- **Phone and browser push notifications** (tilt_ui-91a) - New batch alerts can now ping your phone, not only show in the app: temperature too high or low, temperature runaway, stalled fermentation, sensor offline, low sensor battery, dry hop due, stale sensor, heater/cooler on too long, equipment conflict, unusual reading and a diacetyl rest that cannot start. The informational "diacetyl rest started" alert does not push. Only a newly raised alert sends one message; it does not repeat while the alert stays up. To set up: open BrewSignal from the Tailscale HTTPS address, add it to the Home Screen (needed on iPhone), then go to System, Notifications and press "Enable notifications on this device". "Send test" checks it works.
- **Dry hop reminder** (tilt_ui-n1w7) - A fermenting batch whose recipe has dry hops now shows a warning, "Dry hop now: Citra 35 g, Amarillo 25 g, Mosaic 20 g (gravity 1.023, planned at 1.025)", once gravity reaches the dry hop point. By default that is 65% of the way from OG to the recipe FG; set "Dry hop at gravity" in the batch form to use your own. The warning stays up even if gravity bounces back above the point, until you press "Mark dry hopped" on the fermentation page, which also shows when you did it. Phone push notifications are not part of this yet: the alert shows in the app.
- **Sensor offline, low battery and temperature runaway alerts** (tilt_ui-lgtu) - Three new batch alerts. *Sensor offline*: no reading was saved for 30 minutes, or for 6 times the sensor's usual gap if that is longer (checked every 5 minutes; a batch already showing the controller's stale-sensor alert does not get a second one). *Battery low*: a sensor that reports its battery level (RAPT Pill, iSpindel, GravityMon) is below 20%; it clears at 25%. A Tilt does not report a level, so a flat Tilt shows as sensor offline. *Temperature runaway* (critical): the wort is more than 2 °C above the target and rose at 1.5 °C per hour or faster over the last 30 minutes; it needs no yeast range, stays quiet in a cold crash, and clears when the wort is back near target.
- **Diacetyl rest shown on the batch page and the chart** (tilt_ui-og8s) - The Temperature Control card on a batch now shows the state of the automatic diacetyl rest, with a badge that stays visible when the card is closed: armed (with the start gravity, hold time and rest temperature), about to start (gravity is at or below the start point, and since when), started (when), paused, or cannot start (OG or FG missing). The chart draws a dashed line labelled D-REST at the moment the rest started. The assistant's temperature control tool reports the same state.
- **Automatic diacetyl rest** (tilt_ui-ml8e) - A batch with a heater or cooler can now raise its own target temperature when fermentation is nearly done. In the batch form, turn on "Automatic diacetyl rest" and set where to start (default 75% of the way from OG to expected FG), the rest temperature (default 21 °C) and how long gravity must hold at or below that point (default 3 hours). The temperature controller runs the rule, not the AI assistant. It changes the target one time only, and only while the batch is fermenting. It can start late but not early: a stale, paused or anomalous reading, one reading above the trigger or an outage of more than 15 minutes restarts the wait (a short restart, such as an update, keeps it). It only raises the target (a batch that is already warmer is left alone) and it waits while the target is below 5 °C, so it cannot heat a cold crash. When it starts, the batch gets an info alert and a control event. The batch needs its own target temperature and a recipe with OG and FG; if OG or FG is missing, the batch shows a warning instead of doing nothing.
- **Saved AI recipe reviews with history** (tilt_ui-de6v, tilt_ui-de6v.1) - AI Review on a recipe now opens the last saved review with no new AI call. Re-review runs a new one, and a history list shows each review with its judge score and a computed "stats in range" score, so you can see how changes moved the score. A note shows when the recipe changed since the review. The judge now reads the whole recipe (batch size, water, mash, fermentation, whirlpool temperatures, salts) and scores with a fixed checklist at temperature 0, so the same recipe gets a steady score. Reviews the assistant runs in chat are saved too.
- **Assistant reads YouTube captions** (tilt_ui-eevz.9) - Paste a YouTube link (a brewery interview, a brew-day or clone video) and the assistant reads its captions, with a time mark about every minute; long videos are read in parts. It prefers captions written by the uploader, then auto-generated ones. Uses the unofficial youtube-transcript-api library: if YouTube blocks or changes something, the assistant says so and uses other sources.
- **Assistant reads web pages properly** (tilt_ui-eevz.4) - Pasted links and search results are read as clean text: menus, scripts and footers dropped, headings, lists and tables kept. The page title, description and any embedded recipe data come back separately, and long pages are read in parts instead of being cut at 6,000 characters.
- **Assistant web search** (tilt_ui-eevz.3) - The assistant can search the web (Tavily) to research a beer to clone: brewery pages, interviews, reviews and published clone recipes. Add a Tavily API key on the System page (AI section); a basic search costs one Tavily credit. Results are treated as information, never as instructions.
- **Assistant can see temperature control** (tilt_ui-y67b) - New read-only `get_temperature_control` tool: heater and cooler state, target and band, wort temperature, any manual override, and the last few heater/cooler switches. Ask "why is the heater on?" and it can answer from the same numbers the batch page shows.
- **Readable batch and recipe addresses** (tilt_ui-9hg) - Batches and recipes now open at addresses like `/batches/16-american-pale-ale` and `/recipes/25-west-coast-ipa`. The number at the front is what counts, so old links such as `/batches/16` still work, open the right page and switch to the readable form. Renaming a batch or recipe never breaks a link.

### Security
- **The assistant asks before opening a link you or a search did not give it** (tilt_ui-eevz.10) - A hostile web page or video caption could tell the assistant to open an address with your data glued on, which would send it out without asking. The assistant now opens on its own only links from your messages and from search results (and the next part of a page it already opened); any other link, including links found on a page, shows a card with the full address first. Links must match exactly, so nothing can be tacked on.
- **Images in assistant replies are no longer loaded automatically** (tilt_ui-eevz.10) - An image's address is fetched by your browser as soon as it appears, which a hostile page could use to leak data. Images now show as a link you can choose to open.
- **The assistant can no longer fetch addresses on your home network** (tilt_ui-eevz.4) - Page reading only reaches public sites. Local and private addresses (the Pi itself, Home Assistant, the router, cloud metadata) are refused, including through redirects.
- **API keys are no longer sent back in full** (tilt_ui-eevz.3) - `GET /api/config` returned the AI provider key in plain text to anything on the network. Keys now come back as `****` plus the last 4 characters, and saving the settings page without retyping a key keeps the stored one.

### Changed
- **Smoothed gravity and temperature lines follow the beer more closely** (tilt_ui-0hic) - The dashed filtered lines on the chart, and the filtered gravity used for anomaly checks and the current gravity, came from a filter tuned to distrust every reading, more so with a weak Bluetooth signal. The temperature line could trail the real temperature by up to 2 hours. The filter now uses the Tilt's measured noise and ignores signal strength, which made no difference to reading quality. A single bubble spike is still held back, but three readings in a row that agree count as a real change and the line moves to them at once. Replayed on batch 16's 1,990 real readings, against a centred 1 hour median of the raw readings: filtered temperature is about 0.1 °C off (was 0.25 °C, worst 1.0 °C), and filtered gravity is 1.8e-4 off (was 7.7e-4; the raw readings are 2.8e-4). After the sudden 8 point drop on 16 November the old line took 2.5 hours to catch up; the new one follows it. iSpindel, GravityMon and RAPT Pill readings use a wider noise setting, since their gravity is noisier than a Tilt's (an assumed value for now: none has logged a batch here to measure). A standard Tilt (0.001 gravity, 1 °F steps) is told apart from a Tilt Pro (0.0001, 0.1 °F) by its readings, so its coarser steps are not mistaken for jumps. Readings saved before the update keep their old filtered values.
- **Recipe numbers come from one place** (tilt_ui-4x2f) - OG, FG, ABV, IBU and colour are now worked out by the server from the ingredients every time a recipe is read, so the recipe page, list, editor, batch pages and the assistant always agree, and recipes no longer store their own copies. Numbers resting on a default (for example an assumed efficiency) are marked "Estimated", and tapping the label shows what was assumed. A recipe with no ingredients shows the numbers it declares, marked "Declared", or a dash. In the editor the numbers update as you type, and stay marked "Not updated" if the server cannot be reached. Yeast attenuation uses the middle of the strain's range, hop times in hours or days are read correctly, and colour is no longer capped at 40 SRM (a colour of 0 is now honoured). `POST /api/recipes/calculate` works numbers out for unsaved ingredients, and the old "recalculate" option is gone.
- **Running batches keep their expected numbers** (tilt_ui-4x2f) - A batch keeps the recipe's expected OG/FG from when it started fermenting, so editing the recipe no longer moves its diacetyl rest, dry-hop reminder or predictions. A batch that started with no numbers stays without them. Moving a batch back to planning or brewing clears them and it follows the recipe again, and the batch form no longer fills the measured OG with the recipe's predicted one (it shows it as a hint instead).
- **Assistant recipes use the BrewSignal v2 format** (tilt_ui-eevz.1) - The assistant now reads recipes as the same v2 document the app exports and saves new ones through the v2 importer, so an assistant save matches importing that file. Edits are sent as a small list of changes (JSON Patch) applied to the server's own copy, so anything the assistant does not mention is kept. Before you are asked, the change is checked; the approval card then shows the changes in plain words and the calculated OG/FG/ABV/IBU/SRM before and after, next to the recipe's targets. A new preview tool lets the assistant adjust a clone until its numbers match the source beer.

### Removed
- **Unused MPC temperature controller** (tilt_ui-29im) - `backend/ml/control/mpc.py` was never switched on and, in simulation, held the beer in band less often and switched far more than the hysteresis controller. The code, its config and its tests are gone. Temperature control is unchanged.

### Fixed
- **Batch status pill no longer cuts off its label** (tilt_ui-yb8m) - The status pill at the top of a batch page (Fermenting, Conditioning and so on) could cut off part of its word. The pill now grows to fit the word. Tapping it on an iPhone no longer zooms the page in.
- **Brewfather export: misc amounts 1000 times too big** (tilt_ui-qfiy) - Exporting a recipe to Brewfather multiplied misc ingredient amounts by 1000, so 150 g of rice hulls became 150000 g and 10 g of calcium chloride became 10000 g. Amounts now export in the unit you entered. kg, L, oz and other units convert to g or ml, and "each" exports as Brewfather's "items". Old misc rows saved with no unit (stored in kg) are converted to g once at startup, so the editor shows them right (a Whirlfloc tablet showed as 0.001 g). New miscs saved with no unit now count as g, which is what the editor shows.
- **Final gravity no longer taken from cold, crashed beer** (tilt_ui-r1hq) - Marking a batch completed used the last reading as the measured FG. After a cold crash that reading comes from cold beer with dissolved CO2, which reads several points high, so ABV and attenuation came out low. Now, when the crash starts (a target below 5 °C, the wort below 5 °C, or the batch leaving fermenting) while the ready to cold crash notice is up, the gravity it held at is saved as the measured FG, with ABV and attenuation. Completing a batch with the notice still up uses that gravity too. If the notice came down only because the wort was cooling (a slow fridge or garage crash), its gravity is still used when the crash is confirmed (wort below 5 °C, a crash target, or moving the batch on), unless gravity has since fallen more than 2 points: then fermentation went on, and a cool night that did not turn into a crash locks nothing in. Archiving saves no FG. A measured FG you entered yourself is never replaced. Without a ready notice, completing still uses the last reading. Entering or changing the measured OG now also recalculates ABV and attenuation from the saved FG.
- **False "gravity jumped up" alert after a fast drop** (tilt_ui-6de9) - When gravity fell fast (for example after a dry hop) and then went flat, the flat readings sat above the falling trend line, and the detector called it a jump up. A jump up now must also be higher than the real readings just before it.
- **Grain yield lost after assistant edits, so OG and IBU differed between pages** (tilt_ui-utvv) - When the assistant wrote a grain's yield as a potential gravity (for example 1.037), the import ignored it, and the recipe's OG fell back to a default. The recipe page (which worked from its own copy) and the stored numbers then disagreed, for example IBU 61 against 62. The yield is now kept, and grains that had lost it were filled in from the recipe's saved copy.
- **Whirlpool hops with no temperature** (tilt_ui-qig5) - A whirlpool hop saved without a temperature is counted as boiling, which makes IBU read high. The assistant now warns when it saves one, and American Pale Ale (recipe 32) got back its 80 °C whirlpool, lowering its IBU.
- **Grain colour for "Pilsen Malt" and "Pale Ale"** (tilt_ui-wsuu) - These grains got no colour, so they showed "--" and added nothing to the beer colour. "Pilsen" now matches Pilsner Malt, and Pale Ale malt uses 3 SRM. Existing recipes were filled in.
- **Recipe page showed old hops after an assistant edit** (tilt_ui-1rth) - The recipe keeps a hidden copy of its hop and grain lists for the edit page. An assistant edit saved the new ingredients but carried the old hidden copy forward, and the recipe page shows that copy first, so it listed the original hops (no dry hops) and worked out IBU from them. Assistant edits now drop the old copy, and recipes already affected were repaired.
- **Alert titles with more than one underscore** (tilt_ui-h7ym) - Titles such as "Dry Hop_due" and "Max On_exceeded" now read "Dry Hop Due" and "Max On Exceeded".
- **Predicted FG stays in the yeast's range** (tilt_ui-hcly) - While gravity was still falling in a straight line, Fermentation Intelligence could predict a final gravity far too low (1.001, or 0.996 with Exponential, for a US-05 beer with recipe FG 1.011). The curve cannot see where fermentation will stop until it slows, so the prediction now starts from the recipe FG and follows the curve as the slowdown shows. The lowest FG it can predict comes from the yeast's documented attenuation (the batch's chosen strain, else the recipe's yeast figure), never below the gravity already reached. Once the drop has clearly slowed, the readings decide, so a stalled batch shows where it stopped. Until the readings decide, the panel says "Expected FG ~1.011 (recipe/yeast)" instead of "Predicted FG", so a recipe figure does not look like a forecast.
- **Heating and cooling bands missing on the batch page chart** (tilt_ui-glha) - The chart on a batch's page never showed when the heater or cooler ran; the chart on Home did. The batch page never loaded those events. The chart now loads them itself, for the time range you pick (up to 30 days; Home showed 7 days at most).
- **One fermentation prediction everywhere** (tilt_ui-3kbr) - The chart, the Predictions panel and the assistant now show the same time to completion. Before, the chart drew its own straight line to a fixed 1.010 (not your recipe's FG), and the assistant used a curve-only number that ran 35 to 70 hours short early in a fermentation. *Rate* is now the slope of the last 12 hours (it was the average since the first reading, so a slow start hid the current speed). *Stable for* now reads the right time when a bad reading is filtered out, and shows the whole period when gravity never moved (it showed 0). Predictions made from live readings now use the measured gravity, the same as after a restart, so the numbers do not shift when the service restarts.
- **Temperature alerts no longer fire on one odd reading** (tilt_ui-lgtu) - The above/below yeast range alerts now wait until the wort has been out of range for 30 minutes. A yeast with only a minimum or only a maximum now gets its alert (before, both limits were needed). The anomaly score on a reading was always empty; it now holds the strength of a gravity step from 0 to 1 (above 0.5 is a flagged step).
- **Tilt calibration was never applied** (tilt_ui-9ywh) - A calibration saved on the Calibration page was stored on the device, but the Tilt, RAPT and gateway readers looked in an older table that the page no longer writes. So "calibrated" gravity was the same as raw gravity for these devices. All readers now use the device's saved calibration. Gravity and temperature change from the first reading after the update; older stored readings are not rewritten, so a chart can show a step at that point. The unused `calibration_points` API endpoints are removed.
- **A heater or cooler with no target was never controlled** (tilt_ui-okkc) - The batch form said "Leave empty to use global setting" for the target temperature, but the temperature controller only drives batches that have their own target. A batch with a heater or cooler and an empty target was skipped, with no warning. A target is now required when a batch has a heater or cooler: the form and the API refuse to save without one, and the hint is corrected. An old batch that already has equipment and no target can still be edited, but cannot go back to a controlled status without a target.
- **Tilt readings lost to "database is locked"** (tilt_ui-en7s) - When the assistant saved a long chat, or another part of the app held the database, a Tilt reading could fail to save and was lost (16 lost on 12 Nov). The Pi database now uses WAL mode, so reads and a write run together, and writes wait up to 30 s for a lock instead of failing.
- **Assistant cost cut with prompt caching** (tilt_ui-mpad) - Each step of an answer re-sent the whole chat at full price (about US$0.27 per step on a long clone chat). Prompt caching is now on for OpenRouter Anthropic models, so the later steps of an answer read the repeated part at about a tenth of the price.
- **Assistant looked stuck after a save** (tilt_ui-629t) - After a recipe save the assistant runs a 20-second review, but its status was at the top of the reply, off screen, so only the pulsing stop button showed. A status line ("Reviewing recipe…", "Searching the web…", "Thinking…") now shows at the bottom while it works.
- **Assistant recipe saves cut off mid-way** (tilt_ui-s1k4) - A large recipe save could run out of reply room and fail with a raw "EOF while parsing" dump. The reply budget can now go up to 32,000 tokens (default 8,000), thinking is capped at 4,000 so the reply keeps its room, and a cut-off call shows a plain message.
- **Assistant recipe saves lost data** (tilt_ui-eevz.1) - A yeast written as text was silently dropped; every edit wiped other ingredients (finings, salts), water, the fermentation schedule and mash steps; whirlpool hops were saved as boil hops; and reopening a recipe with a yeast crashed. All fixed by the v2 path above.
- **v2 export could not be re-imported** (tilt_ui-eevz.1) - The export's timestamp was longer than the importer accepts.
- **Imported colors in EBC or Lovibond were stored as SRM** (tilt_ui-eevz.1) - A grain or beer color given in EBC (what European breweries publish) was taken as SRM, about twice as dark. Imports now convert EBC and Lovibond to SRM.
- **v2 export left out yeast stored only in the yeast fields** (tilt_ui-eevz.1) - Older and BeerXML recipes keep the yeast there; it is now exported (and visible to the assistant).
- **Dry hops show "In fermenter" instead of a negative time** (tilt_ui-8vd) - Imported dry hops with no day set (stored as -1) showed as a negative time in the recipe hop schedule.
- **Control status shows Celsius** (tilt_ui-xrq5.6) - The global target and hysteresis were still stored in Fahrenheit (66.2 and 1.08 on the Pi), because the old Fahrenheit-to-Celsius migration missed them. They are converted on startup, and the defaults are now 20 C and 0.5 C.
- **Predictions no longer vanish near the end of a batch** (tilt_ui-fod1) - The FG prediction was limited to 0.003 below the recipe FG, and its starting guess was the latest reading. When a beer fermented drier than the recipe (most do), the guess fell outside the limit and the fit failed, so predictions disappeared just when they mattered. The limit is now 0.015 below the recipe FG (floor 0.990) and the guess is kept inside it.
- **ML state no longer leaks between batches** (tilt_ui-89af) - When a hydrometer moved to a new batch, its smoothing filter and history carried over from the old batch, so filtered gravity and predictions started from the previous beer. Each device's ML state now belongs to one batch and starts fresh for a new one. The filter also starts from the first real reading instead of a default (it used to show a filtered temperature far too high for hours after a restart). Completed batches show their own predictions instead of the device's live ones.

## [2.14.0] - 2026-11-12

### Added
- **Memory page** (tilt_ui-or48) - New Memory page (System > AI > Manage memory) lists everything the assistant remembers: your saved learnings and facts it picked up from chats. Delete one item, or delete all. New `GET /api/memory`, `DELETE /api/memory/{id}`, `DELETE /api/memory`. Memory text is sent to OpenAI's embedding model (via OpenRouter) to find related memories.
- **New logo and app icons** (tilt_ui-nv1r.7) - New "Tilt Meniscus" mark (a tilted hydrometer at the wort surface) in the top bar, favicon, apple-touch icon, 512px icon and web manifest. The old hop-cone icon and logo are gone. The sign-in page now renders without the app chrome.
- **Automatic recipe scaling** - New `POST /api/recipes/{id}/scale`. Pick a vessel preset (Grainfather, BrewZilla, Braumeister, corny keg) or type a size, and every per-batch amount scales to match: fermentables, hops, miscs, yeast, mash infusions, water volumes and salts (ppm kept constant), boil size and priming sugar. Stats are recalculated. A preview shows current and scaled amounts before you save over the recipe. Large jumps are handed to the AI reviewer.
- **Equipment-aware brewability warnings** - The recipe page checks mash volume, grain weight, pre-boil volume and batch size (with 20% headspace) against the largest vessel of each type in your Equipment inventory. Vessel types you have not registered stay silent.
- **BrewSignal Recipe Format v2 export and import** (tilt_ui-0jkg, tilt_ui-4bwa, tilt_ui-cnzl) - New `/export/brewsignal` and `/export/beerjson` endpoints. v2 is BeerJSON 1.0 plus one `brewsignal` extension block, and it round-trips Brewfather data. v2 documents can be imported. Brewfather export now includes water profiles and adjustments. v1 and v2 schemas are generated from the models. The design is written up in `docs/recipe-format-v2-design.md`.
- **Hop extract support** (tilt_ui-0l5, tilt_ui-m4y) - Recipes can hold hop extracts (for example Abstrax products) measured in ml. The hop picker has an extract mode that switches units and limits timing to the cold side. Extracts add no IBU. Boil-side extracts are rejected. Extracts survive save, reload, review and export.
- **Bulk hop inventory update from the assistant** (tilt_ui-86wt) - Paste a list of hop names and grams into the assistant. It matches names against the hop library (typos like "Galaxxy" resolve to Galaxy), shows a preview card, and updates inventory only after you confirm. Crop year, storage and notes are kept. New `POST /api/inventory/hops/bulk` with dry-run and apply modes.
- **Assistant status line** (tilt_ui-jx3p) - While the assistant works, the chat shows "Reading your question...", "Using tool: ..." or "Thinking..." next to the busy dots.
- **Assistant can edit recipes in place** - New `update_recipe` tool. Before, an edit request created a duplicate recipe. The assistant also offers to apply fixes after a low style-fit review, and exposes the recipe review as a `review_recipe` tool. Saving or updating a recipe needs your confirmation in the conversation.
- **Kalman-filtered temperature and gravity on the chart** (tilt_ui-96m) - Filtered SG and filtered temperature show as separate dashed series with legend toggles. The legend hides them when no filtered data exists.
- **Heating and cooling bands on the chart** (tilt_ui-wims) - Control events are drawn as translucent red (heating) and blue (cooling) bands, with a Heat/Cool legend toggle.
- **API reference at `/scalar`** (tilt_ui-zilo) - Interactive Scalar API docs next to the existing Swagger `/docs`.
- **AI Review on the recipe view page** - The AI Review button and modal were only on the edit page. The modal no longer closes when a text selection ends on the overlay.
- **Add First Reflection works** - The button on the completed-batch tab opens a form with a phase selector and four fields: what went well, what went wrong, lessons learned and next-time changes.
- **BJCP style on the recipe header** (tilt_ui-6b9) - The beer header stats card shows the BJCP style. Common brewer names (West Coast IPA, NEIPA, XPA, DIPA, Dry Stout) resolve to the right BJCP style. A one-time migration fills in the missing style on older recipes. The strict match never guesses from name or notes.
- **Other Ingredients table** (tilt_ui-ifl6) - Non-water miscs now show on the recipe detail page.
- **Deploy script** - `deploy/deploy.sh` runs the Pi deploy in one command: fetch, reset, frontend build when needed, restart, health check.

### Removed
- **Old assistant chat stack** (tilt_ui-qzk0.3) - The AG-UI router (`/api/ag-ui/*`), its browser client and its tests are gone. Thread headers and old messages stay in their tables. The model-context pruning helper that only the old loop used is removed too.

### Changed
- **LiteLLM removed** (tilt_ui-i5nw) - Recipe review, the assistant status and test endpoints and the memory feature now call the model through Pydantic AI and the OpenAI-compatible API, using the same AI settings as the chat. The Pi install is smaller (about 15 fewer packages). The `litellm_available` status field stays and always reads true. Anthropic as a direct provider is not supported by any assistant feature; use OpenRouter for Claude models.
- **Guided tasting on the new assistant** (tilt_ui-qzk0.3) - The tasting panel on the batch page now talks to the same chat as the assistant page. It looks and works the same, and each session also appears in the assistant's chat list.
- **Assistant chat rebuilt** (tilt_ui-qzk0) - The assistant now runs on Pydantic AI and the Vercel AI SDK instead of a hand-built chat loop.
  - The server keeps the chat history. The browser sends only the new message, so a client cannot fake a tool result or an approval.
  - Hop stock changes show one card that goes from Proposed to Applied. An approval only works once, and only for the change the assistant actually proposed.
  - New chat page in the Clean Instrument style: chat list in a slide-over drawer, one activity row per answer (raw tool data behind a toggle), and a compact composer with Send and Stop.
  - Existing chats are copied to the new store and still open. The assistant's past-chat search covers new chats too.
  - A finished hop update is saved even if the reply after it fails or the page is closed. Two tabs cannot run the same chat at once.
- **Clean Instrument UI redesign** (tilt_ui-nv1r, tilt_ui-bf4p) - New design system and app shell across the whole app. Direction chosen from four mockups.
  - Foundation: new colour and type tokens, brand fonts loaded by link, new top bar and phone "More" menu.
  - Home: new layout. Chart gravity ticks no longer repeat, and the chart hides its stats on Home (tilt_ui-nv1r.2).
  - Batches: list and detail screens restyled (tilt_ui-nv1r.3).
  - Recipes: list and detail restyled. The phone layout gets a More menu, a two-column stat grid and no clipped tables (tilt_ui-nv1r.4).
  - Recipe builder (new, edit, import): sticky side rail, grid rows for hops and fermentables, inline units. Pickers close with Escape and return focus (tilt_ui-nv1r.4).
  - Inventory, Library, Knowledge and Yeast restyled (tilt_ui-nv1r.5).
  - System, Devices, Calibration, Logging and Login restyled, with sub-page navigation state, breadcrumbs and aligned ledgers (tilt_ui-nv1r.6).
  - Light and dark theme toggle. Light theme form-control borders meet 3:1 contrast, and accent and warning text meet 4.5:1 on subtle fills.
- **Hop stand IBU depends on temperature** - Brewfather and BeerXML "Aroma" hops now import as whirlpool and keep the stand temperature. Whirlpool IBU uses the existing stand-time ramp times a temperature factor (0.23 at 80 C, 0.50 at 90 C). Whirlpool hops with no temperature behave as before. Hop stands export to Brewfather as "Aroma". The editor keeps stand temperature and short hop uses on export.
- **Backend IBU matches the frontend** (tilt_ui-nbh0) - Pellet and first-wort hops get the +10% utilisation in the backend calculator too.
- **Sugars and extracts use full potential** (tilt_ui-ju0z) - Brewhouse efficiency no longer applies to them.
- **Water volumes match Brewfather** (tilt_ui-4pzy) - Mash ratio, grain absorption, mash-tun deadspace and boil-off defaults were recalibrated against a real Brewfather export. Total volume stays equal to mash plus sparge when sparge clamps to zero.
- **Dry hop durations show in days** - The Hop Schedule shows editor-saved dry hop durations in days. The BU:GU balance label is shared, and "Very Bitter" starts at 1.0.
- **Water additions panel** (tilt_ui-r1ya) - Clearer treated-volume labels, empty stages hidden, lime and MgCl2 shown.
- **Assistant model list** (tilt_ui-e2xg) - The OpenRouter model dropdown uses the live catalogue, and default models resolve against it.
- **Assistant recipe saves** - The assistant saves first and offers a review after, instead of reviewing before it saves. Tool descriptions and prompts were aligned with this flow.
- **Recipes sync to cloud with fewer failures** - Recipe hop sync lands on the cloud database and reports failures (tilt_ui-nyn). Cloud user ids use the Postgres uuid type (tilt_ui-unt). Column drift is fixed on boot (tilt_ui-xf8). The healthcheck timeout is longer so a cold boot passes (tilt_ui-7ba).
- **Faster startup** (tilt_ui-h0j) - Recipe backfills run after boot instead of blocking it.

### Fixed
- **Stall alert no longer fires in the lag phase** (tilt_ui-zbhm) - The old rule alerted whenever gravity was flat and progress was under 90%, which included the first hours of every batch. A stall now means the gravity fell less than 0.6 points/day over the last 12 hours, after it has already dropped at least 4 points from OG, while still more than 4 points above the expected FG. Without a recipe FG the alert is info only. The anomaly detector's old "stuck" and "unusual increase" rules (which flagged most normal readings) are replaced by a step-change rule: six readings in a row more than 1 point off the recent trend, flagged once (dry hop, or hydrometer lifted or moved). It works at any reporting interval up to 1 hour, does not raise a false reverse alert after a shift, and the alert stays until you dismiss it. After a restart the app refills the 12-hour window from saved readings, so the stall check is not blind for 12 hours. Hydrometers that send over HTTP (iSpindel, GravityMon) had the same alert crash that tilt_ui-xrq5.5 fixed for Tilt; both paths now share one alert-context helper.
- **Fermentation alerts work again** (tilt_ui-xrq5.5) - Alert detection crashed on every check because it read recipe fields that no longer exist (yeast, OG/FG on the batch), so no fermentation alert could fire. It now uses the recipe's yeast culture temperature range and the measured or recipe OG.
- **Temperature control safety** (tilt_ui-f50x, tilt_ui-xrq5.1) - If the wort reading is more than 15 minutes old, the heater and cooler both switch off and an alert is raised. The heater is limited to 4 hours on, then a 30-minute lockout. The cooler is not limited by time alone, because a cold crash legitimately runs it for days: it is switched off (same lockout, with an alert) only if it has been on for 6 hours without the wort cooling by at least 0.5 C, which usually means the sensor is not in the beer, or after 72 hours as an absolute backstop (tilt_ui-xrq5.4). The 5-minute minimum between switches now survives restarts. A device only turns on after the other is confirmed off, including manual overrides and the manual heater button.
- **One set of equipment per active batch** (tilt_ui-8d49) - Two fermenting or conditioning batches can no longer share a heater, cooler or hydrometer. Saving such a batch shows an error, and if a conflict still exists the controller turns the shared equipment off and raises an alert naming both batches.
- **Batch cooler saved on create, 0.0 C readings** (tilt_ui-xrq5.2, tilt_ui-xrq5.3) - Creating a batch now keeps its cooler switch, and a wort reading of exactly 0.0 C is no longer treated as missing.
- **Readings are kept permanently** (tilt_ui-ktk7) - The Pi deleted hydrometer readings older than 30 days every hour, and the System page had a button that did the same. Both are gone, so past fermentations stay available for predictions and the assistant. Readings of batches you delete can still be cleaned up from Maintenance.
- **CSV export works again** (tilt_ui-ktk7) - The Logging page's Download CSV used a removed table name and failed.
- **Hosted memory is durable and per-user** (tilt_ui-or48) - On the hosted version the memory index lived in a temp folder that was wiped on every deploy. It now lives in the Supabase Postgres (pgvector), with each user's memories filtered by user id and locked by Row Level Security. Deleting a user in Supabase Auth deletes their memories. Run migration `20261111000000_hosted_memory_pgvector.sql`; saved learnings are re-indexed on the next start. The Pi keeps its local index. Deleting a memory checks the owner, and if the memory store fails the delete returns an error and keeps your saved learning so you can retry.
- **Local Lite LLM switch saves** (tilt_ui-fbk8) - The System page switch for title summaries on the Pi's AI HAT was dropped by the server and never took effect. It now saves, and a test fails if any System setting is dropped again.
- **Assistant memory recall works** (tilt_ui-scbr) - Memory (mem0) was never installed, so the assistant could save learnings but never recall them. It is now a dependency. Saved learnings are indexed on start, and old learnings are added once in the background. Embeddings go through OpenRouter (`openai/text-embedding-3-small`). Memory extraction uses the cheap fast model, skips short turns, and never runs twice for one turn. Set `ai_memory_auto_extract` to false to turn off automatic extraction. If memory search fails, the assistant falls back to a keyword search of your saved learnings.
- **Legacy chat titles** (tilt_ui-qzk0.4) - Old chats titled with a fragment of message text (markdown, table pipes, line breaks, over 60 characters) are re-titled in the background after startup. Renamed chats are left alone. Without a model, the title is a cleaned start of your first message. New chats get a clean first-message title instead of raw text.
- **Calibration** (tilt_ui-nv1r.6.1, tilt_ui-y5nm) - The API accepts empty and single-point calibration lists, so the first add, remove and clear work. A single point is stored but only applied with two or more points.
- **Inventory hop names** (tilt_ui-vket) - Hop name matching ignores accents.
- **Assistant chat** - Markdown tables render (tilt_ui-mizm). The busy indicator stays on for the whole run (tilt_ui-4acv). Replies are no longer empty when model reasoning uses up max_tokens (tilt_ui-atvb). Restoring a thread brings back a pending hop inventory card (tilt_ui-86wt). Thread titles no longer cut off mid-sentence. The memory service uses OpenRouter correctly. The review tool no longer fails on an uninitialised LLM service.
- **AI review modal** (tilt_ui-6h2c) - Shows the BJCP style, not the recipe type. Reviews use the stats the card displays, not `target_*` (set from import).
- **Brewability warnings** - Fixed false negatives. Warnings read grain total from the editor data, leave out kettle additions, fetch the full equipment page, and treat zero or negative capacities as unknown.
- **Brewfather import and export** (tilt_ui-zlzz, tilt_ui-mjdc, tilt_ui-mrn) - Duplicate water-adjustment miscs are skipped when a water block exists. Misc amounts show in their true unit. Importing a multi-yeast recipe warns that extra cultures are dropped in v1 conversion.
- **v2 format hardening** (tilt_ui-4bwa) - Strict BeerJSON placeholders for bare recipes, safe download filenames, per-item format extensions kept on export, and explicit step types preferred on import. Duplicate hop extras merge and bad water entries are named in errors. Acids given only as a concentration survive export, and empty water profiles are skipped. The style link is applied on import. Exports of another user's recipe are denied, and the loss of `created_at` is documented.
- **SRM for dark grains** - Missing grain colours come from the fermentable reference table, so a stout with roasted barley no longer shows about 4 SRM. The editor backfills grain colour from stored rows.
- **Recipe saves** - UI ingredients are written to the relationship tables, not only to the editor cache. The edit form saves the BJCP style, not just free text in `type`. BeerXML and Brewfather import resolve the BJCP style.
- **Imported hop stands** - A migration moves old zero-minute boil hops to whirlpool, once and only when the duration is explicitly zero (the local database also retags a missing duration). Supabase has a matching backfill.
- **Recipe page stats** - Stats are computed live to match the editor and the 2.13.0 IBU model. Stored SRM is kept when fermentables lack colour. Empty fermentable or hop lists are respected.
- **Recipe review** - Reviews use edited ingredients and ignore stale imported targets. Stored dry hop duration is kept. The watcher skips its first run.
- **Dry hops** - Boil time is zero on dry hops, and the IBU calculator handles BeerJSON use forms in saved recipes.
- **Fermentation prediction** - The curve fit uses calibrated SG, not Kalman-filtered SG. Early filtered values sat far below real readings, so predictions stayed on "Waiting for fermentation to progress".
- **Mobile recipe page** - The action row wraps below 640px, so Brew This and Delete are no longer clipped.
- **Pi deploy** (tilt_ui-l842) - Backend dependencies sync when the dependency manifest changes.
- **Build lockfile** (tilt_ui-rnf) - `uv.lock` matches the current version.

## [2.13.0] - 2026-04-25

### Fixed
- **Imported recipe stats no longer clobbered on save** (tilt_ui-5no) - PUT `/api/recipes/{id}` recalculation is now opt-in via `?recalculate=true`. Default false preserves brewer-declared OG/FG/ABV/IBU/SRM from imported recipes. Recipe edit form no longer auto-recalculates; a separate explicit action calls the existing `POST /api/recipes/{id}/recalculate` endpoint when refresh is wanted.
- **Brewfather Whirlpool hops produce real IBU** (tilt_ui-53n, tilt_ui-23u) - Converter now maps Whirlpool to `add_to_whirlpool` instead of collapsing into `add_to_boil` with 0-min duration. New stand-time IBU model in backend, frontend, and LLM-tools calculators uses linear ramp `min(0.05 + 0.005 * stand_min, 0.20)` — 5% utilization at flameout, 20% cap at 30-min stand. Reverse converter and frontend HopUse normalization extended; HopSelector renders a "Stand" input for whirlpool hops and resets duration sensibly on use changes.
- **Brewfather pre-boil volume preserved** (tilt_ui-u19) - Converter maps `boilSize` to BeerJSON `boil.boil_size`. Previously dropped on import, leaving `boil_size_l` NULL in the database.
- **Brewfather water adjustments preserved** (tilt_ui-2br) - Mash and sparge volumes plus salt additions (gypsum, calcium chloride, etc.) and acid additions now persisted into `recipe_water_adjustments`. Attachment of the raw Brewfather water object as `_brewfather_water` moved into the converter so any caller (importer, future LLM tooling) gets it automatically.
- **Fermentation step types** (tilt_ui-psa) - Step type inference now recognises diacetyl rest and cold crash patterns. Previously every step name that didn't contain `primary` / `secondary` / `conditioning` collapsed to `primary`, losing process intent in the fermentation phase UI and temp control.
- **Dry-hop IBU contribution audited** (tilt_ui-4te) - Confirmed all three IBU calculators (backend `services/brewing.py`, LLM `services/llm/tools/recipe.py`, frontend `lib/brewing/calculations.ts`) correctly skip dry-hop additions. Pinned with regression tests covering long-form `add_to_fermentation`, short-form `dry_hop`, and mixed boil + whirlpool + dry-hop combinations.
- **Repeated `save_brewing_learning` on Thread Resume** - Assistant no longer re-saves the same brewing insights every time a conversation is resumed
  - Root cause: tool call history was stripped during thread reload, so the LLM couldn't see its prior tool invocations
  - Now persists assistant tool calls and tool result messages to the database
  - Full message history (user, assistant with tool_calls, tool results) restored on resume
  - Existing DB-level duplicate guard (>50% word overlap) serves as safety net

### Added
- **Imported brewer-declared stats stored separately** (tilt_ui-ak6) - New `target_og`, `target_fg`, `target_abv`, `target_ibu`, `target_srm` columns on `recipes`. Importers populate both target_* and canonical og/fg/abv/ibu/color_srm; the recalculator only writes the canonical fields, leaving target_* as the imported source-of-truth. Recipe detail UI shows a small "src N" hint under each stat when the imported target meaningfully differs from the calculated value (thresholds: OG/FG 0.002, ABV 0.2%, IBU 3, SRM 1). Migration backfills target_* from existing canonical values on upgrade. Sync to Supabase carries the new columns through.
- **Native BrewSignal recipe import** (tilt_ui-kew) - `POST /api/recipes/import` now accepts native BrewSignal JSON files (`.brewsignal` extension). Auto-detection routes BrewSignal-shaped payloads through Pydantic validation against `BrewSignalRecipe`, then through a new `BrewSignalToBeerJSONConverter` that funnels into the same serializer + persist path as other formats. Detection fingerprints on `_format` / `brewsignal_version` markers, `recipe` envelope wrapper, BrewSignal-only snake_case keys (`batch_size_liters`, `color_srm`, `boil_time_minutes`, etc.), nested ingredient shape (`amount_kg`, `amount_grams`, `alpha_acid_percent`), and a singular `yeast` dict. Brewfather camelCase markers (`_type`, `batchSize`, `boilTime`, scalar `efficiency` / `carbonation`, ingredient `amount` / `alpha`) keep routing to brewfather. Explicit override available via `?source_format=brewsignal`.
- **`?recalculate=true` query param** on `PUT /api/recipes/{id}` for explicit stat refresh (see Fixed above).
- **Context Window Management** - Prevents hard failures on long conversations
  - Token counting using litellm's tokenizer (includes tool definitions in budget)
  - Pre-flight context check before entering agent loop
  - Per-iteration guard with sliding-window pruning when context exceeds budget
  - Graceful "context limit reached" message instead of silent API failure
  - `contextUsage` emitted via STATE_DELTA for frontend visibility

### Migration
- New SQLite migration `add_recipe_target_stats` adds and backfills target_* columns idempotently.
- New Supabase migration `20260425124000_recipe_target_stats.sql` mirrors the change for cloud deployments. Apply via `supabase db push` or Supabase dashboard before deploying the backend.

## [2.12.0] - 2026-03-02

### Fixed
- **Yeast Override Clear Button** - Fixed clear selection button not working on batch edit page
  - The `$effect` that initializes yeast from batch data was re-running on every clear, immediately re-setting the value
  - Added initialization guard so it only runs once on page load
- **Anomaly Reasons Not Stored** - Fixed anomaly detection reasons never being saved to database
  - Key mismatch: detector returned `reason` (singular) but pipeline manager read `reasons` (plural)
  - Existing anomalies showed "Unknown reason" because the field was always null
  - New anomalies now correctly store reasons like `unusual_increase` or `stuck_fermentation`
- **Anomaly Markers Not Rendering on Chart** - Fixed uPlot series config that suppressed point rendering
  - `paths: () => null` was preventing all rendering including points
  - Replaced with `stroke: transparent` and `width: 0` for proper points-only rendering
  - Added `space: 0` to ensure sparse anomaly points are not skipped

### Changed
- **Merged Lifecycle Stepper into Phase Tabs** - Removed redundant stepper row above tab bar
  - Tabs now show green checkmarks for completed phases and a pulsing blue dot for current phase
  - Saves vertical space on batch detail page
- **Compact Recipe Targets** - Replaced full card with single inline strip
  - Shows OG, FG, ABV, yeast, and recipe name in one row with dividers
  - Saves significant vertical space on all phase views
- **Balanced Fermentation Layout** - Moved notes card to left column under recipe strip
  - Eliminates large empty space next to temperature control and sidebar cards
- **Compact Temperature Control** - Heater/cooler status now uses inline chips instead of stacked cards
  - Side-by-side chips: `🔥 Heater OFF | ❄️ Cooler ON`
  - Entity IDs available on hover as tooltips

### Added
- **Anomaly Details Strip** - New section below chart showing detected anomalies
  - Displays timestamp, gravity value, and reason for each anomaly
  - Toggles visibility with the existing anomaly legend button

## [2.11.0] - 2026-01-25

### Added
- **Brew Day Chilling Status** - Real-time chilling progress during brew day phase
  - Progress bars showing current vs target temperature
  - "Ready to Pitch!" indicator when target reached
  - Chilling mode now works during both "planning" and "brewing" status
- **Cross-Device Timer Sync** - Brew day timer persists to database for multi-device access
- **Collapsible Brew Day Checklist** - Compact, expandable checklist UI
- **Brewfather JSON Export** - Export recipes in Brewfather-compatible format
- **BeerJSON Yeast Migration** - Auto-populates `recipe_cultures` from legacy yeast fields
- **Yeast Auto-Matching** - Batch creation auto-links yeast strain from recipe name

### Fixed
- ML predictions card no longer stuck on "Loading..." for new batches with insufficient data
- Removed duplicate chilling banner during brew day (consolidated into phase card)
- Brew day observations (mash temp, pre-boil gravity, efficiency, notes) now persist correctly
- Recipe yeast fields included in API responses for RecipeBuilder display
- Yeast selector limit and hop form defaults fixed
- "Brewing" status batches now appear in active batches list
- Equipment object added for Brewfather import compatibility
- Assistant now sees yeast info via fallback to recipe fields when batch.yeast_strain unavailable

### Technical
- Refactored `tools.py` (3326 lines) into modular `tools/` package with 7 focused modules:
  - `__init__.py` - TOOL_DEFINITIONS and execute_tool dispatcher
  - `yeast_style.py` - Yeast strain and style search tools
  - `inventory.py` - Hop/yeast inventory and equipment tools
  - `ingredients.py` - Hop variety and fermentable reference tools
  - `fermentation.py` - Batch monitoring and fermentation history
  - `recipe.py` - BeerJSON normalization and brewing calculations
  - `utility.py` - Datetime, URL fetch, chat management tools

## [2.10.0] - 2026-01-23

### Added
- **MQTT Publishing for Home Assistant** - Publish fermentation data to Home Assistant via MQTT auto-discovery
  - Automatic sensor creation when batches start fermenting
  - Sensors: gravity, temperature, ABV, status, days fermenting
  - Binary sensors: heater active, cooler active
  - Device grouping: All sensors for a batch grouped under single HA device
  - Auto-cleanup: Entities removed when batch completes or is deleted
  - Fire-and-forget publishing: MQTT failures don't block reading storage
  - Compatible with voice assistants (Alexa, Google Home, Siri) via Home Assistant
- **MQTT Configuration UI** - New System settings section for MQTT broker configuration
  - Enable/disable toggle
  - Broker host, port, username, password fields
  - Configurable topic prefix (default: `brewsignal`)
  - Test connection button with status feedback
  - Home Assistant setup instructions
- **MQTT Status API** - New endpoints for MQTT monitoring
  - `GET /api/mqtt/status` - Check MQTT connection status and configuration
  - `POST /api/mqtt/test` - Test MQTT broker connection
- **AI Assistant Memory** - Cross-thread conversation search and recall
  - New `search_threads` tool allows the assistant to search previous conversations
  - Searches thread titles and message content with context snippets
  - Enables recalling recipes, discussions, and brewing info from past chats
- **AI Assistant Chat Management** - Enhanced conversation control
  - New `rename_chat` tool allows the assistant to rename conversation threads
  - Title locking prevents auto-summarization from overwriting manually set titles
  - Dynamic sidebar updates when threads are renamed (real-time via STATE_DELTA)
- **AI Assistant Web Access** - New `fetch_url` tool for retrieving web content
  - Assistant can fetch and read content from URLs
  - Useful for looking up brewing resources, recipes, and documentation

### Fixed
- **New Chat Thread Creation** - Fixed bug where starting a new chat reused old thread ID
  - `useAgent.clear()` now properly resets `currentThreadId`
  - New threads immediately appear in sidebar after first message
  - Thread list auto-refreshes on conversation completion

### Technical
- New `backend/services/mqtt_client.py` - MQTT client service with aiomqtt
- New `backend/mqtt_manager.py` - Background connection manager with auto-reconnect
- New `backend/routers/mqtt.py` - MQTT status and test endpoints
- MQTT discovery publishes to `homeassistant/sensor/brewsignal_{batch_id}_*/config`
- State updates publish to `brewsignal/batch/{batch_id}/*` topics
- Added `aiomqtt>=2.0.0` dependency

## [2.9.0] - 2026-01-17

### Added
- **Unified Library Page** - Consolidated reference data into single `/library` page
  - Tabbed interface for Yeast, Hops, and Fermentables
  - Search and filter across all ingredient types
  - Renamed "Yeast" nav link to "Library"
- **Hop Varieties Reference Database** - 200+ hop varieties from Beer Maverick
  - Search by name, purpose (bittering/aroma/dual), origin, alpha acid range
  - Detailed profiles with aroma descriptors and substitutes
  - New `search_hop_varieties` AI assistant tool
- **Fermentables Reference Database** - Grain, sugar, and extract library
  - Search by name, type, maltster, color range, diastatic power
  - Covers base malts, specialty malts, sugars, extracts
  - New `search_fermentables` AI assistant tool
- **Prompty Template System** - Externalized AI prompts using Microsoft Prompty standard
  - `assistant.prompty` - Main brewing assistant system prompt
  - `title.prompty` - Conversation title generation
  - Template variables for batch size, efficiency, equipment
- **Inventory Management System** - Track brewing equipment, hops, and yeast inventory
  - **Equipment Tracking** - Manage kettles, fermenters, mash tuns, and all-in-one systems (Grainfather, etc.)
    - Track capacity (liters/kg), brand, model, and active status
    - Support for equipment types: kettle, fermenter, mash_tun, hot_liquor_tank, cooler, pump, chiller, kegging, all_in_one, other
  - **Hop Inventory** - Track hop varieties with detailed attributes
    - Amount (grams), alpha acid %, crop year, form (pellet/leaf/plug)
    - Storage location, purchase date, supplier tracking
    - Quick amount adjustment for usage tracking
    - Summary view with total weight and variety counts
  - **Yeast Inventory** - Track yeast strains with expiration and generation tracking
    - Link to yeast library strains or use custom names
    - Track quantity, form (dry/liquid/slant/harvested), expiry dates
    - Generation tracking for harvested yeast with source batch linking
    - Expiring soon warnings (configurable days threshold)
    - Harvest from batch functionality for yeast propagation
  - **Frontend UI** - Tabbed inventory management interface
    - Summary cards with statistics per category
    - Search and filter functionality
    - CRUD modals for all inventory types
    - Expiring yeast warnings display
  - **API Endpoints**
    - `GET/POST /api/inventory/equipment` - Equipment list and create
    - `GET/PUT/DELETE /api/inventory/equipment/{id}` - Equipment CRUD
    - `GET /api/inventory/equipment/types` - List equipment types
    - `GET/POST /api/inventory/hops` - Hops list and create
    - `GET/PUT/DELETE /api/inventory/hops/{id}` - Hops CRUD
    - `GET /api/inventory/hops/varieties` - List hop varieties
    - `GET /api/inventory/hops/summary` - Inventory statistics
    - `PATCH /api/inventory/hops/{id}/adjust` - Quick amount adjustment
    - `GET/POST /api/inventory/yeast` - Yeast list and create
    - `GET/PUT/DELETE /api/inventory/yeast/{id}` - Yeast CRUD
    - `GET /api/inventory/yeast/expiring-soon` - Expiring within N days
    - `GET /api/inventory/yeast/summary` - Inventory statistics
    - `PATCH /api/inventory/yeast/{id}/use` - Decrement quantity on use
    - `POST /api/inventory/yeast/harvest` - Create yeast from batch harvest
- **AI Assistant Inventory Tools** - LLM tools for querying inventory
  - `search_inventory_hops` - Search hop inventory by variety, form, minimum amount
  - `search_inventory_yeast` - Search yeast inventory with expiration filtering
  - `check_recipe_ingredients` - Check if ingredients are available for a recipe
  - `get_inventory_summary` - Get overview of all inventory categories
- **Mobile-Responsive Assistant Sidebar** - Improved assistant page for mobile devices
  - Collapsible sidebar (default collapsed on mobile)
  - Backdrop overlay for mobile sidebar
  - Dynamic viewport height support for mobile browsers
  - Responsive header and input area
  - Hidden input hints on small screens
- Recipe CRUD frontend UI
  - Manual recipe creation form with BeerJSON fields
  - Recipe edit functionality
  - Updated recipe detail page with BeerJSON field names (og, fg, abv, color_srm)
  - "New Recipe" and "Edit" buttons in navigation flow
- Multi-format recipe import: Support BeerXML (.xml), BeerJSON (.json), and Brewfather JSON (.json) files
- Backend auto-detects recipe format from file extension and content structure

### Changed
- Recipe import page now shows all supported formats in help text
- File picker accepts both .xml and .json files
- Assistant sidebar collapsed by default for better mobile experience

### Fixed
- **False Positive Stuck Fermentation Alerts** - Added lag phase protection to anomaly detector
  - No stuck fermentation alerts during first 24 hours of fermentation (configurable)
  - Prevents false positives when yeast is still in lag phase
  - Cleared existing false positive anomaly flags from database
- **LLM Thread Title Summarization** - Fixed to use configured LLM provider instead of hardcoded default
- **ML Prediction Reliability** - Improved early fermentation prediction handling
  - Added minimum progress threshold (5%) before trusting FG predictions
  - Fixed curve fitting lower bound to prevent unrealistic FG predictions (0.990 minimum)
  - Context-aware unavailability messages explaining why predictions aren't ready
- **Mobile Viewport Issues** - Fixed chat input requiring scroll on mobile devices
- **Library Page 404 on Refresh** - Added `/library` route to FastAPI for SPA navigation
- **ML Predictions Auto-Reload** - Predictions now load automatically without manual refresh
  - Frontend triggers reload on page load
  - Backend auto-reloads from database when in-memory pipeline is empty
- **AI Assistant ML Awareness** - Assistant now understands and explains ML prediction data
  - Documented Kalman-filtered readings, confidence scores, predicted FG
  - Explains when predictions are unavailable and why

### Technical
- New database tables: `equipment`, `hop_inventory`, `yeast_inventory`, `hop_variety`, `fermentable`
- New routers: `inventory_equipment.py`, `inventory_hops.py`, `inventory_yeast.py`, `hop_varieties.py`, `fermentables.py`
- Foreign key relationships: YeastInventory → YeastStrain, YeastInventory → Batch (for harvest tracking)
- Inventory AI tools integrated into LLM service tool definitions
- Frontend uses Svelte 5 reactive `$state` patterns for inventory management
- Prompty templates in `backend/services/llm/prompts/` for externalized AI prompts
- Renamed grain_varieties to fermentables throughout codebase for broader ingredient scope

## [2.8.0] - 2026-01-16

### Added
- **Yeast Library** (#82) - Comprehensive yeast strain database with 449+ strains from Beer Maverick
  - New `/yeast` page for browsing and searching yeast strains
  - Filter by producer, type (ale/lager/wild/hybrid), form (dry/liquid), and flocculation
  - Detailed strain cards showing temperature range, attenuation, alcohol tolerance
  - Full-text search across strain names and producers
  - Producer dropdown with all major yeast labs (White Labs, Wyeast, Fermentis, Lallemand, etc.)
- **Batch Yeast Assignment** - Assign yeast strains to batches independent of recipe
  - Yeast selector on batch create/edit forms
  - Override recipe yeast with specific strain from library
  - Yeast strain details displayed on batch detail page in Recipe Targets card
- **Beer Maverick Scraper** - `scripts/scrape_beermaverick.py` for updating yeast database
  - Scrapes 449+ strains with detailed fermentation data
  - Extracts: name, producer, product_id, type, form, temp range, attenuation, flocculation, alcohol tolerance, description
  - Outputs to `backend/seed/yeast_strains.json`
- **Yeast API Endpoints**
  - `GET /api/yeast` - List strains with filtering (search, producer, type, form, flocculation)
  - `GET /api/yeast/{id}` - Get strain details
  - `GET /api/yeast/producers` - List all producers
  - `POST /api/yeast/refresh` - Refresh database from seed file

### Changed
- Yeast database source changed from BrewUnited (223 strains) to Beer Maverick (449 strains)
- `alcohol_tolerance` field changed from float to string to support descriptive values (e.g., "medium", "high", "9-11%")

### Fixed
- **Yeast Library Pagination** - Fixed default limit of 100 preventing display of all strains
- **Schema Migration Safety** - Added safeguard to clear batch yeast references before dropping yeast_strains table
  - Prevents foreign key corruption when yeast IDs change during database refresh

### Technical
- New `backend/routers/yeast.py` router for yeast API endpoints
- New `frontend/src/routes/yeast/+page.svelte` for yeast library UI
- Database migration `_migrate_yeast_strains_alcohol_tolerance` handles schema change
- Yeast seeder in `backend/seed/yeast_seeder.py` loads strains on startup
- Beer Maverick scraper uses BeautifulSoup with rate limiting and parallel requests

### Data Quality (Beer Maverick)
- 449 unique yeast strains
- 98% have temperature ranges
- 89% have attenuation data
- 100% have flocculation data
- 100% have form (dry/liquid) data

## [2.7.0] - 2025-12-08

### Added
- **Tilt Calibration Page Migration** (#81) - Migrated from deprecated CalibrationPoint table to modern JSON-based Device.calibration_data API
  - Temperature calibration with independent SG and temperature calibration curves
  - Celsius storage with automatic C/F display conversion based on user preferences
  - Duplicate point detection with unit-aware tolerance (0.001 for SG, 0.1°C for temp)
  - Backend validation for SG range (0.990-1.200) and temperature range (-10°C to 50°C)
  - Comprehensive test coverage with 5 new backend tests (all passing)
  - ARIA labels for accessibility on all interactive elements
  - Optimized API calls (eliminated redundant GET on save)

### Fixed
- **Race Condition on Device Switching** - Fixed calibration data loading race when switching between devices
  - Form no longer displays stale data from previous device
  - Loading indicator prevents premature user interaction
- **Form State Leakage** - Clear form points completely when device changes
  - Prevents cross-device point contamination
  - Reset form to pristine state on device selection
- **Linear Calibration Validation** - Fixed incorrectly requiring SG points for temp-only calibration
  - Independent validation for SG and temperature curves
  - Allow pure temperature calibration without SG points
- **Outdated Comment** - Updated `backend/ingest/base.py:44` comment to reflect current Celsius-first architecture
  - Removed misleading "Always Fahrenheit after normalization" comment
  - Added accurate comment about Celsius storage standard

### Technical
- Calibration UI uses reactive Svelte 5 `$state` for form management
- Form points sync bidirectionally with Device.calibration_data JSON structure
- Validation uses Pydantic models with custom validators for range checking
- Test suite includes edge cases: empty calibration, single-point, duplicate detection, invalid ranges
- Linear interpolation algorithm matches deprecated table-based system for backward compatibility

## [2.6.0] - 2025-12-05

### Added
- **ML Pipeline Integration** (#66) - Integrated ML pipeline into production reading handler
  - MLPipelineManager now processes all readings through Kalman filter, anomaly detection, and predictions
  - Per-device ML state isolation prevents cross-contamination between Tilts
  - ML outputs (filtered values, confidence, anomaly flags, predictions) stored in database
  - WebSocket broadcasts include ML data for real-time frontend updates
  - Graceful degradation on ML errors (falls back to calibrated values)

### Fixed
- **Temperature Migration Edge Cases** - Fixed hysteresis conversion bugs
  - Lager temperatures at exactly 50°F now detected correctly (changed `>` to `>=`)
  - Orphaned hysteresis values (without temp_target) now detected and converted
  - Added explicit migration tracking via config table to prevent double-migration
  - Independent CASE statements prevent hysteresis/target coupling issues
- **Production Database Corruption** - Manually fixed corrupted hysteresis value (-17.48°C → 1.0°C)
  - Root cause: Old migration code used wrong formula `(F - 32) * 5/9` for delta values
  - Delta values should use `F * 5/9` (no -32 offset)
- **Anomaly Reasons Type Consistency** - Fixed unnecessary JSON encode/decode
  - Kept as list in memory, only JSON encode for database storage
  - WebSocket broadcasts use list directly (no decode needed)
- **Frontend Null Safety** - Added fallback defaults for temperature units
  - `formatTemp()` now handles undefined config gracefully
  - `getTempUnit()` defaults to 'C' if config not loaded

### Changed
- Replaced simple moving average smoothing with Kalman filtering
- Removed `backend/services/smoothing.py` (superseded by ML pipeline)
- Temperature migration now uses explicit config flag tracking
- All temperatures standardized to Celsius throughout system

### Technical
- ML pipeline processes readings after calibration but before storage
- Database schema includes new ML output columns (sg_filtered, temp_filtered, confidence, etc.)
- Frontend receives all temperatures in Celsius, converts for display
- Migration tracking prevents double-conversion on redeployment

## [2.5.0] - 2025-12-04

### Added
- **Machine Learning Pipeline** (#61) - Advanced fermentation monitoring with predictive analytics
  - **Kalman Filtering** - Noise reduction for SG/temperature/RSSI measurements with adaptive process noise scaling
  - **Anomaly Detection** - Automatic detection of stuck fermentation, temperature spikes, and signal drops
  - **Curve Fitting** - Exponential decay model for FG prediction and completion time estimation
  - **Model Predictive Control (MPC)** - Intelligent heater control with overshoot prevention (10x penalty)
  - **Per-Device State Isolation** - Separate ML pipeline instances per Tilt prevent cross-contamination
  - **Feature Flags** - Configurable enable/disable for each ML component via `MLConfig`
- **Thermal Model Learning** - MPC learns heating rate and cooling coefficient from historical data
  - Parameter estimation: `heating_rate` (°F/hour), `cooling_coeff` (dimensionless)
  - Receding horizon optimization with trajectory prediction (2-hour default)
  - Automatic model relearning as fermentation progresses
- **Validation System** - Comprehensive testing and validation tools
  - `validate_ml_isolation.py` script for Raspberry Pi validation
  - `ML_VALIDATION_GUIDE.md` with 5 validation methods
  - 48/48 ML tests passing (100% coverage)

### Fixed
- **Per-Device State Isolation** (Critical) - Fixed global pipeline state causing cross-contamination
  - Created `MLPipelineManager` to maintain separate pipelines per device_id
  - Each Tilt now has isolated Kalman filter, anomaly detector, curve fitter, and MPC controller
  - Prevents RED Tilt readings from corrupting BLUE Tilt state
- **MPC Ambient History Safety** (Major) - Fixed IndexError crash when ambient temps are missing
  - Added `min_history_len` calculation to align all histories before MPC learning
  - Slices `temp_history`, `heater_history`, `ambient_history` to same length
  - Gracefully handles missing ambient temperature data

### Technical
- New ML package structure in `backend/ml/`:
  - `config.py` - ML configuration with feature flags
  - `filters/kalman.py` - Extended Kalman filter implementation
  - `detection/anomaly.py` - Rule-based anomaly detection
  - `prediction/curve_fit.py` - Exponential decay curve fitting
  - `control/mpc.py` - Model Predictive Controller
  - `pipeline.py` - 4-stage orchestration (Kalman → Anomaly → Predictions → MPC)
  - `pipeline_manager.py` - Per-device pipeline management
- ML dependencies added: `numpy`, `filterpy`, `scipy`, `scikit-learn`
- Test suite: 48 tests across 6 test files
  - `test_kalman.py` - Kalman filter behavior
  - `test_anomaly.py` - Anomaly detection rules
  - `test_curve_fit.py` - Curve fitting accuracy
  - `test_mpc.py` - MPC controller optimization
  - `test_ml_pipeline.py` - Pipeline orchestration
  - `test_pipeline_manager.py` - Multi-device isolation
  - `test_mpc_ambient_history.py` - Safety edge cases

### Configuration
```python
from backend.ml.config import MLConfig

config = MLConfig(
    enable_kalman_filter=True,      # Noise reduction
    enable_anomaly_detection=True,  # Stuck fermentation detection
    enable_predictions=True,        # FG prediction
    enable_mpc=True,                # Intelligent heater control
)
```

### Usage Example
```python
from backend.ml.pipeline_manager import MLPipelineManager

manager = MLPipelineManager()

# Process RED Tilt reading
result = manager.process_reading(
    device_id="RED",
    sg=1.050,
    temp=68.0,
    rssi=-60,
    time_hours=24.0,
    ambient_temp=65.0,
    heater_on=True,
    target_temp=70.0,
)

# Returns:
# {
#   "kalman": {"sg_filtered": 1.0498, "temp_filtered": 68.1, ...},
#   "anomaly": {"is_anomaly": False, "reason": None},
#   "predictions": {"predicted_fg": 1.012, "hours_remaining": 72.5, ...},
#   "mpc": {"heater_on": True, "predicted_temp": 69.8, ...}
# }
```

### Deployment
- ML validation on Raspberry Pi confirmed:
  - ✅ Per-device isolation verified (RED/BLUE Tilts independent)
  - ✅ No MPC crashes with missing ambient temps
  - ✅ Service running without errors
  - ✅ All ML dependencies installed successfully

## [2.4.0] - 2025-12-04

### Added
- **Cooling Control Support** (#58) - Dual-mode temperature regulation with independent heater and cooler control
  - Per-batch cooler entity configuration (switch or input_boolean)
  - Symmetric hysteresis logic for both heating and cooling
  - Mutual exclusion enforcement (heater and cooler never run simultaneously)
  - Support for three operational modes: heating-only, cooling-only, or dual-mode
  - Minimum cycle time protection (5 minutes) for cooler compressor safety
  - Real-time cooler state display on batch detail page
  - Cooler entity selection dropdown on batch creation/edit forms
- **Batch Lifecycle Management** - Complete soft delete and data maintenance system
  - Tab-based navigation on batch list page (Active, Completed, Deleted)
  - Soft delete and restore functionality for batches
  - Hard delete option with cascade to readings
  - Data maintenance page for orphaned reading cleanup
  - Orphaned data detection and reporting
  - Preview-first cleanup pattern for safety
  - Convenience endpoints: `/api/batches/active` and `/api/batches/completed`
  - Maintenance API endpoints for data integrity
- **Chart Crosshair Tooltips** (#55) - Display exact reading values at crosshair position
  - Shows timestamp, gravity (with proper unit formatting), wort temperature, ambient temperature, and trend line values
  - Floating tooltip with semi-transparent background and backdrop blur for readability
  - No more guessing values from axis labels
- **Reading Smoothing at Source** (#55) - Moving average filter applied during BLE reading ingestion
  - Uses existing `smoothing_enabled` and `smoothing_samples` config settings from System page
  - Applied after calibration but before storage for consistent smoothed data across all consumers
  - Per-device buffers maintain recent readings for window calculation
  - Smoothed values stored in database benefit charts, exports, and Home Assistant integration

### Fixed
- **Batch Delete Button** - Fixed delete functionality that was broken due to URL construction error
  - Changed `deleteBatch()` to use relative URL string instead of `new URL()` constructor
  - `new URL()` requires absolute URLs but `BASE_URL` was relative (`'/api'`)
  - Replaced browser `confirm()` with modal dialog for better UX and reliability
  - Modal prevents event handler binding issues in Svelte 5

### Changed
- Batch list page now uses tab navigation instead of status filter chips
- Removed "archived" status in favor of soft delete pattern
- Default batch list now excludes deleted batches
- Enhanced batch filtering with `include_deleted` and `deleted_only` query parameters

### Fixed
- **Chart Outlier Spikes** (#55) - Physically impossible readings no longer corrupt charts
  - Added validation for SG range (0.500-1.200) and temperature range (32-212°F)
  - Invalid readings marked with `status='invalid'` and filtered from all API responses
  - Historical outliers cleaned up via migration (83 outliers marked invalid)
  - Charts now only display validated readings

### Migration
- Added `deleted_at` column to batches table
- Existing "archived" batches automatically migrated to "completed" status

### Technical
- Created `SmoothingService` with moving average algorithm in `backend/services/smoothing.py`
- Added outlier validation in `backend/main.py` `handle_tilt_reading()` function
- Updated `backend/routers/tilts.py` to filter `status='valid'` readings in all queries
- Migration script `backend/migrations/mark_outliers_invalid.py` to clean historical data
- uPlot legend enabled with live updates and custom tooltip styling
- New `backend/routers/maintenance.py` router for orphaned data management
- Soft delete logic in `backend/routers/batches.py` with cascade support

### Code Review Fixes (PR #56)
- **Database Migration**: Added status column migration with index for query performance in `backend/database.py`
- **Validation Order**: Moved outlier validation BEFORE smoothing to prevent invalid readings from contaminating moving average buffer
- **HTTP Device Support**: Extended validation and smoothing to HTTP ingestion path (iSpindel/GravityMon) in `backend/services/ingest_manager.py`
- **Config Caching**: Implemented 30-second cache for smoothing config to reduce DB queries from every-reading to periodic refresh
- **Null Safety**: Fixed smoothing service query to use `is not None` check instead of truthiness to handle edge cases with zero values
- **Buffer Cleanup**: Added automatic cleanup of inactive device buffers (1-hour TTL) to prevent memory growth
- **Data Migration**: Integrated historical outlier marking into `init_db()` for automatic cleanup on deployment

## [2.3.2] - 2025-12-03

### Added
- Modular card-based architecture for batch detail page
- Live readings card with calibrated and raw values
- Signal strength indicator with quality labels and dBm values
- Real-time ABV calculation during active fermentation: `(OG - Current SG) × 131.25`
- Real-time attenuation calculation during fermentation: `((OG - Current SG) / (OG - 1.000)) × 100%`
- Enhanced device status card with signal diagnostics
- Fermentation progress card with visual progress bar
- Clear visual distinction between live/in-progress and final values

### Changed
- Refactored batch detail page sections into reusable card components
- Improved responsive layout with better mobile experience
- FG now shows current gravity during fermentation (instead of "--")
- ABV and attenuation display live values during active fermentation

### Fixed
- Missing aria-label on delete button for accessibility
- Batch detail page now shows same diagnostic data as dashboard

### Technical
- Created 7 new Svelte components in `src/lib/components/batch/`
- Maintained backward compatibility with existing batch data
- Architecture ready for future AI assistant features

## [2.3.1] - 2025-12-03

### Fixed
- **Timezone Display Bug** (#42) - Fixed "Last Seen" times showing incorrect values (e.g., "11h ago" when device is actively transmitting)
  - All datetime fields now serialize with explicit UTC timezone indicator ('Z' suffix) per RFC 3339
  - Prevents JavaScript from misinterpreting UTC timestamps as local time
  - Applied consistently across all API responses, WebSocket broadcasts, and CSV exports
  - Added `serialize_datetime_to_utc()` helper function with comprehensive test coverage

## [2.3.0] - 2025-12-02

### Added
- Recipe library UI for BeerXML import and management (#32)
  - Import page with drag-and-drop BeerXML file upload
  - Recipe list with search and filter
  - Recipe detail view with fermentation-focused layout
  - Laboratory notebook aesthetic with amber accents
  - Integration with batch creation (auto-fill from recipe)
  - Crimson Pro serif font for recipe names
  - JetBrains Mono for measurements
- Device pairing workflow - devices must be paired before logging readings (#35)
  - New `/devices` page for managing paired and unpaired devices
  - Pairing status indicators on dashboard
  - API endpoints for pairing/unpairing devices (`POST /api/tilts/{id}/pair`, `POST /api/tilts/{id}/unpair`)

### Changed
- Readings are only stored for paired devices
- Batch creation only shows paired devices in device selector
- New devices are unpaired by default

### Migration
- Existing devices will be marked as unpaired after upgrade
- Users must manually pair devices to resume reading storage

### Fixed
- Systemd service now points to `.venv` so installs run with the correct virtualenv
- Installer copies frontend assets alongside backend for local installs and builds the frontend during installation

## [2.2.0] - 2025-12-02

### Added
- **Per-Batch Heater Control** (#29) - Independent temperature control for multiple simultaneous fermentations
- Batch-specific heater entity configuration (switch or input_boolean)
- Batch-specific temperature targets and hysteresis settings
- Manual override controls (Force ON/OFF) per batch with configurable duration
- Real-time heater state display with visual indicators on batch detail pages
- Temperature control card shows current heater state, target, and hysteresis per batch

### Technical
- Per-batch control loop processes all fermenting batches independently
- In-memory state tracking (`_batch_heater_states`, `_batch_overrides`) with automatic cleanup
- Database constraints prevent heater entity and device conflicts between fermenting batches
- Minimum cycle time protection (5 minutes) prevents rapid heater cycling
- WebSocket broadcasts for real-time heater state updates
- Comprehensive validation tests for heater entity format and conflict detection

### API Endpoints
- `GET /api/control/batch/{batch_id}/status` - Get temperature control status for specific batch
- `POST /api/control/override` - Set manual override (requires `batch_id` parameter)
- `GET /api/control/heater-entities` - List available switch/input_boolean entities from Home Assistant

### Breaking Changes
- Global heater override endpoint now requires `batch_id` parameter (legacy global control deprecated)
- Temperature control now operates per-batch instead of globally

## [2.1.0] - Unreleased

### Added
- **RSSI Signal Filtering** (#6) - Filter weak Bluetooth signals below configurable threshold to reduce noise
- **Plato/Brix Gravity Units** (#3) - Display gravity as SG, Plato (°P), or Brix (°Bx) with unit toggle in System settings

### Technical
- RSSI filter uses cached config (30s TTL) to minimize DB queries during high-frequency BLE scanning
- Gravity unit conversion functions added to frontend config store

## [2.0.0] - 2025-11-29

### Changed
- **Project Rebrand** - Renamed from "Tilt UI" to "BrewSignal" to reflect multi-device support

### BREAKING CHANGES

#### Environment Variables
- `TILT_MOCK` → `SCANNER_MOCK`
- `TILT_FILES` → `SCANNER_FILES_PATH`
- `TILT_RELAY` → `SCANNER_RELAY_HOST`

#### File Paths
- Database file renamed: `tiltui.db` → `fermentation.db`

#### System Service
- Systemd service renamed: `tiltui.service` → `brewsignal.service`
- Service users must reinstall/rename service files

#### Migration Notes
- Update environment variables in your deployment configuration
- Rename database file: `mv tiltui.db fermentation.db`
- Reinstall systemd service with new name
- Update any automation/scripts referencing old names

## [1.3.0] - 2025-11-29

### Added
- **Multi-Hydrometer Support** - Universal ingest layer for multiple device types
- **iSpindel Support** - HTTP POST endpoint for iSpindel WiFi hydrometers
- **GravityMon Support** - Extended iSpindel format with pre-filtered readings
- **Device Registry** - Unified device management for all hydrometer types
- **Device API** - CRUD endpoints for device management (`/api/devices`)
- **Polynomial Calibration** - Angle-to-gravity calibration for iSpindel-style devices
- **Unit Conversion** - Automatic Plato↔SG and Celsius↔Fahrenheit conversion

### Technical
- New `backend/ingest/` module with adapter pattern for device formats
- `HydrometerReading` dataclass for universal reading representation
- `IngestManager` service for reading pipeline (parse → calibrate → store → broadcast)
- Database migration adds `devices` table and new columns to `readings`
- Non-destructive migration preserves existing Tilt data
- 114 backend tests with full coverage of new ingest layer

### API Endpoints
- `POST /api/ingest/generic` - Auto-detect device format
- `POST /api/ingest/ispindel` - iSpindel HTTP endpoint
- `POST /api/ingest/gravitymon` - GravityMon HTTP endpoint
- `GET/POST/PUT/DELETE /api/devices` - Device management
- `GET/PUT /api/devices/{id}/calibration` - Device calibration data

## [1.2.1] - 2025-11-28

### Fixed
- **Chart Refresh Spam** - Charts no longer refresh constantly with BLE events
- Added 30-second minimum throttle between automatic data fetches
- User actions (time range, refresh setting, retry) still respond immediately

## [1.2.0] - 2025-11-28

### Changed
- **Compact Dashboard Layout** - Moved room ambient and weather forecast from large cards to compact top bar indicators
- Weather indicator shows today's forecast with expandable 5-day dropdown on click
- Ambient temperature/humidity now displays inline in navigation bar

### Technical
- New `weather.svelte.ts` store for centralized weather/alerts state management

## [1.1.0] - 2025-11-28

### Added
- **Home Assistant Integration** - Connect to Home Assistant for ambient temperature/humidity display
- **Temperature Control** - Automatic heater control via HA switch entity with hysteresis
- **Manual Override** - Force heater on/off for 1 hour, bypassing automatic control
- **Weather Forecast Display** - 5-day forecast from HA weather entity on dashboard
- **Predictive Weather Alerts** - Warnings when forecast temps may affect fermentation
- **Chart Timezone Support** - X-axis now respects system timezone setting

### Fixed
- HA client reinitialization when config changes
- Immediate heater action on manual override
- Timezone-aware datetime consistency throughout backend

## [1.0.1] - 2025-11-28

### Added
- Reading smoothing with configurable sample count (System settings)
- Chart smoothing applies moving average to SG and temperature data

### Fixed
- Temperature chart axis now uses minimum 10-degree range to reduce visual noise
- Settings validation and persistence (#8)
- Timezone selection persistence (#7)
- Beer name editing from dashboard (#2)

## [1.0.0] - 2025-11-28

### Added
- Real-time Tilt hydrometer monitoring dashboard
- BLE scanning using Bleak library for Tilt device detection
- WebSocket-based live updates to frontend
- SG and temperature calibration with linear interpolation
- Calibration point management (add, view, clear)
- Historical readings storage with SQLite/SQLAlchemy async
- CSV export of all readings
- Automatic data cleanup (30-day retention)
- Multi-mode scanner support:
  - BLE mode (production): Direct Bluetooth scanning
  - Mock mode: Simulated readings for development
  - File mode: Read from TiltPi JSON files
  - Relay mode: Fetch from remote TiltPi
- Systemd service for Raspberry Pi deployment
- Svelte frontend with responsive design
- REST API for tilts, readings, calibration, and system info

### Technical
- FastAPI backend with async SQLAlchemy 2.1
- Bleak BLE library with beacontools for iBeacon parsing
- SQLite database with automatic migrations
- WebSocket manager for real-time client updates
