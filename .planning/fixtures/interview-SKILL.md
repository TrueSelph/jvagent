---
name: interview
description: Conduct the two-field rehearsal registration interview.
spec: jv
requires-actions: [InterviewAction]
allowed-tools: [interview__start, interview__get_status, interview__set_fields, interview__next_field]
interview:
  title: Rehearsal registration
  fields:
    - key: full_name
      prompt: What is your full name?
      required: true
    - key: email
      prompt: What is your email address?
      required: true
---
Start the rehearsal registration on request. Use the interview tools to open the
session and save only what the visitor supplies. Ask one question at a time in
the declared order. Continue the active session on subsequent turns.
