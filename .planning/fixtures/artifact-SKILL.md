---
name: artifact
description: Create and publish a requested plain-text rehearsal artifact.
requires-actions: [FileInterfaceAction]
allowed-tools: [file_interface__write_file, file_interface__share_file]
---
Use the file interface to write the named plain-text file with the supplied exact
content. When the write succeeds, use the share tool to issue a download link and
include the returned URL. If sharing is unavailable, say so accurately. Never
invent a URL or report a download from a pathname.
