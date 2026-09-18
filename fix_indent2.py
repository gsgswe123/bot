import re

with open('core.py', 'r', encoding='utf-8') as f:
    lines = f.readlines()

# Find the _state_playing section that's over-indented (at line 7674)
start_idx = None
end_idx = None
for i, line in enumerate(lines):
    if 'async def _state_playing' in line and start_idx is None:
        start_idx = i
    if start_idx is not None and i > start_idx and 'async def _handle_playing_command' in line and end_idx is None:
        end_idx = i
        break

print(f"Start: {start_idx}, End: {end_idx}")

new_section = '''    async def _state_playing(self) -> None:
        """Wait for the track to end, for a command, or for the watchdog tick.

        This replaces the unbounded `await self._next_event.wait()`. Even if the end signal is
        lost entirely -- no AudioPlayer, no callback, a dead socket -- the wait returns after
        PLAYER_WATCHDOG_TICK seconds and the watchdog decides what to do.

        FIX for "stuck on old song": The previous race condition between the after-callback
        and a SKIP command could lose the SKIP. Now, after processing any state change, we
        drain any commands that arrived during the transition -- so a SKIP that arrived while
        the after-callback was firing is never dropped.
        """
        pid = self._playback_id
        waiter = asyncio.create_task(self._next_event.wait(), name=f"end_wait:{self.guild.id}")
        try:
            cmd = await self._race_command(waiter, timeout=PLAYER_WATCHDOG_TICK)
        finally:
            if not waiter.done():
                waiter.cancel()

        ended = self._next_event.is_set()

        # Drain any commands that arrived while the end-of-track signal was firing.
        # This is the key fix: previously a SKIP command arriving at the same instant as
        # the after-callback would be put back into the queue but then silently ignored
        # because the state machine transitioned to ENDED without re-reading it.
        if ended and cmd is not None:
            # The command arrived alongside the end signal. Put it back so it is processed
            # in the ENDED state (e.g., a SKIP during a finished track should advance,
            # not replay).
            try:
                self._cmd_queue.put_nowait(cmd)
            except Exception:
                pass

        if ended:
            self._set_state(PlayerLoopState.ENDED, reason=self._end_reason or "finished")
            return

        if cmd is not None:
            await self._handle_playing_command(cmd)
            return

        await self._watchdog_tick(pid)

'''

new_lines = new_section.split('\n')
# Add trailing newline to each
new_lines = [l + '\n' for l in new_lines]

lines[start_idx:end_idx] = new_lines

with open('core.py', 'w', encoding='utf-8') as f:
    f.writelines(lines)

print(f"Replaced lines {start_idx} to {end_idx} with {len(new_lines)} lines")