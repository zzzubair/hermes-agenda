# Install Agenda

Agenda is a [Hermes Agent](https://github.com/NousResearch/hermes-agent) plugin for global and per-project tasks. Hermes defaults to global tasks and shows a count for each project. This file is the install prompt for a Hermes agent.

Install the agenda plugin for me: https://github.com/zzzubair/hermes-agenda

1. Run `hermes plugins install agenda` (if it isn't in the catalog on this Hermes, clone the repo into $HERMES_HOME/plugins/agenda), then `hermes plugins enable agenda`.
2. Ask me what to call me and set plugins.entries.agenda.settings.user_name.
3. Tell me the timezone this machine uses. Only if I say it's wrong for me, set plugins.entries.agenda.settings.timezone to mine (IANA, e.g. Asia/Tokyo). Otherwise leave it empty.
4. Ask me how hard-deadline reminders should reach me when I'm not chatting. Explain each option in one line:
   - wake: install the wake plugin (https://github.com/zzzubair/hermes-wake). At the deadline you get woken and message me yourself.
   - cron: no extra plugin. A one-shot Hermes cron job posts the reminder to a channel I pick (telegram, discord, bot-chat, local). Ask which and set plugins.entries.agenda.settings.cron_deliver.
   - off: no alarms. Items still come up the next time I talk to you.
   Set plugins.entries.agenda.settings.reminders to my choice. If I pick wake, install it and follow its README.
5. Explain that coding agents sharing this store see global tasks in project sessions by default. Mention `agenda config show_global off` to hide them there. If I use several machines, point me to [the SSH setup](README.md#using-several-machines). Keep the Hermes profile that schedules alarms on the machine holding the lists.
6. Tell me to start a new chat, since the tool loads in new sessions. In that chat, add a test item due today, list it and drop it.
