# VibePulse on the hardware already on the desk

**Start with Shift Board.** It answers one question from across the room: which agent last needed attention? A saved snapshot makes it possible to judge the layout and privacy choices before implementing a P4 board port.

The board names below refer to the owned Waveshare ESP32-P4-WIFI6-Touch-LCD-7B-C, the ESP32-S3-ePaper-3.97-Kit and the stacked 64×32 vibematrix panels. Effort estimates cover a first useful prototype by one developer. A native port or physical qualification adds time. The paper repository already has an 800×480 one-bit USB protocol. Its SD, battery and sleep behavior need separate bench evidence. The P4 camera, speaker, touch and matrix layouts below are design targets based on the supplied hardware inventory.

| Concept | What it does and why it belongs on this display | Board and prototype effort | A shareable moment on X |
|---|---|---|---|
| **Shift Board** | Two large lanes summarize the last Claude and Codex states. A waiting or error state becomes the headline. Someone returning to the desk can tell where to look without exposing commands or project names. | P4, half a day for the browser study | In one shot, open a waiting fixture, then an idle fixture. The desk changes from a call for attention to quiet. |
| **Last page of the day** | Pin one hand-written next step and the date to paper when ending a session. The e-paper keeps the note visible after the computer goes away. | Paper over existing USB, one day | Close the laptop and walk back the next morning to the same unfinished sentence. |
| **Across-room call light** | Three stacked matrix bands show WAIT, WORK and DONE only on observed events. An outline and a short word distinguish states in monochrome too. Missing input gets a dash. | Matrix at 64×96, one to two days | Film the terminal and the distant panel in one frame as a real wait begins. |
| **Bench notebook** | Tap the P4 to capture a single local camera still, then pair it with a short typed bench note. Compare the previous and current wiring side by side. | P4 camera and touch, two to three days after camera bring-up | A tap reveals the one moved jumper across two real photographs. |
| **Paper score** | Display one line of a locally supplied talk script at a time. Use the existing three-way switch to rehearse without a scrolling screen. Later, read a text file from a qualified SD path. | Paper, one day over USB | A close-up of a thumb advancing the talk while the laptop lid stays shut. |
| **Room replay** | Replay recorded state transitions as columns of pixels, with time advancing only from recorded timestamps. A gap stays blank. A working session becomes a small visual history. | Matrix, one to two days | A whole debugging session builds into a 64-column strip that fits in a single photo. |
| **Listening bench** | Pair visible state transitions with an optional short local chime selected on the touchscreen. A preview button lets the owner hear the sound before enabling it. | P4 speaker and touch, one to two days after audio bring-up | Record the first completed task followed by its chime, then tap mute for silent mode. |
| **Two-room handoff** | Choose a handoff phrase on the P4 and explicitly pin it to paper over the local host. The takeaway card remains readable while the touch display returns to work. | P4 and paper, two to four days | One continuous shot follows a note from the bright touchscreen to the unplugged paper panel. |
| **Quiet sign** | Choose “Recording”, “Available” or “Back soon” on the P4. Show the selected phrase across the stacked matrix, clipped to fit each physical tile. Only a deliberate touch changes it. | P4 and matrix, one to two days | Tap “Recording” at the desk and pan to the matching door sign. |

## Try Shift Board

![Claude waiting and Codex idle in the 1024×600 browser study](tools/mockups/shift-board/preview.png)

Open [Shift Board](tools/mockups/shift-board/index.html) in a desktop browser at 1024×600. Choose **Open snapshot** and select `sim-fixtures/agent-status-claude-waiting.json`. Claude should read **Waiting**, Codex **Idle**, and the headline **Waiting for input**. Open `sim-fixtures/agent-status-codex-error.json` to compare an error. **Clear** returns both lanes to **Unavailable**.

This proof of concept reads a user-selected v2 JSON file into memory and displays only allowlisted states. It has no network dependencies, persistence, command actions, or hardware driver. The displayed states belong to the saved snapshot. For the next decision, judge the headline and two lanes at arm’s length. A live P4 firmware port would need freshness handling, touch verification and a separate on-device trial.
