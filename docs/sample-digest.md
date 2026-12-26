# Why the express train made everyone late

*The Last Platform · Fictional episode* · [Read the transcript](the-last-platform.txt) ·
[Try it with your model](../README.md#try-one-episode)

These excerpts come from one run of the general summary prompt with Gemini 4 Neon.
The listening recommendation is shown first. The email normally opens with the
summary. Your model may choose a different passage. To see the complete
email layout, download [the rendered HTML](sample-email.html) and open it
locally. The source is fictional, and the [numbers are worth checking](#check-a-number).

## Worth listening in full?

**7/10.** Hearing the live on-location walk captures the planner's genuine,
unscripted realization of his own blind spot in real time.

**Best passage:** `00:02:00`–`00:05:00` — Mira and Jo walk from the last carriage
with a stroller, get shut out of the lift while watching the ferry through the
glass, hear the ferry horn at four minutes, and pause as Jo realizes he stopped his
stopwatch too early for the second time.

> **From the transcript at 04:30**
>
> Jo Vale: “Sorry. I'm starting it again. I've been stopping that clock in the
> wrong place twice now. We still have to get to the gate.”

## TL;DR

A railway timetable planner explains how speeding up the North Quay express by
eight minutes made connecting commuters twelve minutes late by breaking their ferry
transfer, and how a live station walk and a four-minute schedule shift fixed it.

## Selected takeaways

- Shifting departure later erased the speed gain at the transfer point: moving the
  train 10 minutes later to give riders more time to leave work meant arriving two
  minutes later overall, shrinking the ferry connection from six minutes to four.
- End-to-end ticket scans exposed the failure immediately: comparing evening train
  and ferry scans across the first five weekdays showed only 38% of connecting riders
  made the planned boat.
- Moving the train departure four minutes earlier restored reliability without
  changing stops or speed: expanding the transfer window to eight minutes lifted the
  five-weekday connection rate from 38% to 91%.

## Notable claims & predictions

**Jo Vale** forecasts that at least 85% of connecting evening riders will make the
ferry in January 2027, hedged on the covered footbridge staying open and noting the
revised timetable has not yet been tested in snow.

## Find the forecast

Suppose you remember a footbridge but forget the name of the show.
With the [optional MCP server](mcp.md#what-to-ask), ask your assistant to
search saved transcripts for `footbridge`. Here’s what `search_transcripts`
returned from a two-episode example archive.

> …If the covered footbridge stays open, I expect at least eighty-five percent of connecting evening riders to make that ferry in January 2027…

Ask for the surrounding lines with `get_episode`. At **06:30**, Vale adds
“We haven't tried this in snow.” The forecast depends on the bridge staying open.
The standalone preview doesn't save anything to this archive.

## Check a number

One generated highlight says the timetable broke the ferry connection
“for two-thirds of evening riders.” At **00:30**, Vale says two-thirds
*needed* the ferry. At **05:30**, the ticket scans show that 38% of
those connecting riders made it. These are different groups. A timestamp
can help you check a claim even when the summary gets it wrong.

[Set up your first feed](../README.md#quickstart)
