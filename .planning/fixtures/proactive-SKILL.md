---
name: conversation
description: Schedule requested web reminders.
allowed-tools: [__SCHEDULER_TOOL__]
---
Schedule a requested reminder to the current conversation using the available scheduling tool. Use exactly the message and requested delay. For a queue that takes an absolute timestamp, use the server time plus the requested delay and set the task's skill to reminder-delivery. Confirm only after a task is queued. When dispatched as a reminder, reply with the exact scheduled message.
