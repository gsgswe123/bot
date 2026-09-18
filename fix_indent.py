import re

with open('core.py', 'r', encoding='utf-8') as f:
    lines = f.readlines()

# Find the section boundaries
start_idx = None
end_idx = None
for i, line in enumerate(lines):
    if '# ---- ENDED / FAILED' in line and start_idx is None:
        start_idx = i
    if 'async def _fail_current' in line and start_idx is not None and end_idx is None:
        end_idx = i
        break

print(f"Start: {start_idx}, End: {end_idx}")

# The correct replacement section (properly indented as class methods)
new_section = """    # ---- ENDED / FAILED -----------------------------------------------------------------

    def _force_end(self, reason: str) -> None:
        \"\"\"End the current track without waiting for an after-callback.

        FIX: The previous version did not clear pending skip/seek flags or drain
        the command queue. When a SKIP arrived just before _force_end (from the
        watchdog or a racing after-callback), the command sat in the queue and
        was processed in the next IDLE iteration -- where _handle_idle_command
        for SKIP sets self.current = None, which then causes _pick_from_queue
        to return None (queue was already consumed by the ENDED handler),
        silently dropping the next track. Now we explicitly drain stale SKIP
        commands and mark _end_reason so _state_ended processes repeats correctly.
        \"\"\"
        self._invalidate_playback()  # resets _end_reason, so set it afterwards
        self._kill_audio()
        # Drain any pending SKIP/SEEK/REPLAY commands that arrived just before
        # the forced end. These are stale: the track is already ending, and
        # re-applying them in the next state (IDLE or RESOLVING) would skip the
        # *next* track or seek a track that was never started.
        try:
            while True:
                stale = self._cmd_queue.get_nowait()
                if stale.kind in (PlayerCmd.SKIP, PlayerCmd.SEEK, PlayerCmd.REPLAY):
                    if stale.kind == PlayerCmd.SKIP:
                        self._skip_requested = True
                    log.debug(
                        "guild=%s draining stale %s command during _force_end",
                        self.guild.id, stale.kind,
                    )
                    continue
                # STOP/PAUSE/PLAY: put them back, they may still be valid
                self._cmd_queue.put_nowait(stale)
                break
        except asyncio.QueueEmpty:
            pass
        self._end_reason = reason
        self._set_state(PlayerLoopState.ENDED, reason=reason)

    async def _state_ended(self) -> None:
        # A skip that raced the after-callback still counts as a skip.
        reason = "skip" if self._skip_requested else (self._end_reason or "finished")
        self._skip_requested = False
        ended = self.current
        # Audio delivered by this source, read before _invalidate_playback() tears the session
        # down. Frame-derived, so a pause or a stall does not inflate it (see played_seconds()).
        if ended is not None:
            metrics.bump("playback_seconds", self.played_seconds())
        # Retire the session before touching the queue: no late callback may be mistaken for the
        # end of the *next* track.
        self._invalidate_playback()
        self._kill_audio()

        if self._stop_requested:
            await self._apply_stop()
            return

        if self._manual_replay and ended is not None:
            self._set_state(PlayerLoopState.RESOLVING, reason="replay after end")
            return

        if ended is not None:
            self.history.append(ended)

        if self.repeat_mode == RepeatMode.ONE and ended is not None and reason != "skip":
            # Deliberate change: /skip now escapes repeat-one instead of replaying the same
            # track, where pressing skip looked like the button did nothing.
            self.current = ended
            self._manual_replay = True
            self._manual_seek_to = 0
            self._play_failures = 0
            self._set_state(PlayerLoopState.RESOLVING, reason="repeat one")
        else:
            if self.repeat_mode == RepeatMode.ALL and ended is not None:
                self.queue.append(ended)
            self.current = None
            self._play_failures = 0
            self._set_state(PlayerLoopState.IDLE, reason=f"ended ({reason})")
            # Drain commands put back by _state_playing's end-of-track race so they
            # aren't processed stale in the next IDLE iteration. A SKIP here means
            # "advance to next now" -- consume it so it doesn't carry forward and
            # skip the following track.
            if not self._cmd_queue.empty():
                cmd = self._cmd_queue.get_nowait()
                if cmd.kind == PlayerCmd.SKIP:
                    self._skip_requested = False
                    # Don't put it back -- it was consumed
                elif cmd.kind == PlayerCmd.PLAY:
                    # Queue signal -- put it back so IDLE picks it up naturally
                    self._cmd_queue.put_nowait(cmd)
                elif cmd.kind not in (PlayerCmd.SEEK, PlayerCmd.REPLAY):
                    # STOP: put back for _apply_stop
                    self._cmd_queue.put_nowait(cmd)
                # SEEK/REPLAY during end: discard (the track already ended, seeking is moot)
        await self._safe_panel_update()

"""

new_lines = new_section.split('\n')
# Add trailing newline to each
new_lines = [l + '\n' for l in new_lines]

lines[start_idx:end_idx] = new_lines

with open('core.py', 'w', encoding='utf-8') as f:
    f.writelines(lines)

print(f"Replaced lines {start_idx} to {end_idx} with {len(new_lines)} lines")
