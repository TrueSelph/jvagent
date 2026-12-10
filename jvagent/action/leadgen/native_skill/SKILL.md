---
name: leadgen-base
description: Collect and store contact details for a declared lead skill.
allowed-tools: [leadgen__capture, leadgen__retrieve, leadgen__status]
---

Follow the selected lead skill's domain rules. Use the selected skill name when
calling its lead tools. Use retrieve to inspect the caller's profile and field
catalogue. On a lead turn with newly supplied fields, call capture before drafting
the reply. Save all fields supplied this turn, including any declared decline
value. Use the selected skill's canonical keys in the capture tool description.
One capture call handles the submission. Ask for any applicable missing field
and keep profile data private. A stored receipt confirms that details were
saved. Only claim delivery to a team, notification or follow-up when
independently confirmed.
