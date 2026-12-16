/** Notify observers without allowing logging failures to affect the build. */
export function emitProgress(onProgress, event) {
  try { onProgress?.(event); } catch {}
}

export function progressStage(onProgress, stage) {
  const started = performance.now();
  emitProgress(onProgress, { type: 'start', stage });
  return () => emitProgress(onProgress, { type: 'complete', stage, elapsedMs: performance.now() - started });
}

/** Announces the named steps of a stage in run order as `step (n / total)`; only steps that really run are listed. */
export function progressSteps(onProgress, steps) {
  let index = 0;
  return () => {
    emitProgress(onProgress, { type: 'step', step: steps[index], index: index + 1, total: steps.length });
    index += 1;
  };
}

export const PROGRESS_INTERVAL = 5000;

/** Counts one row phase, reporting every PROGRESS_INTERVAL rows and once at the end. */
export function progressCounter(reportProgress, label, total) {
  let count = 0;
  let reported;
  const report = () => {
    reported = count;
    reportProgress(label, count, total);
  };
  return {
    tick(rows = 1) {
      const before = Math.floor(count / PROGRESS_INTERVAL);
      count += rows;
      if (Math.floor(count / PROGRESS_INTERVAL) !== before) report();
    },
    done() {
      if (reported !== count) report();
    },
  };
}

/**
 * One line per stage. A TTY keeps a single live line (innermost stage, its step or count) that each finished stage
 * replaces with its `completed` line; other streams receive only the `completed` lines. Entry points call `fail()`
 * when the build throws, which marks every unfinished stage, innermost first, as `failed`.
 */
export function createDictionaryProgress(stream = process.stdout) {
  const open = [];
  let activeLine = false;
  let finalCount;
  const live = (text) => {
    if (!stream.isTTY) return;
    stream.write(`\r\u001b[2KDictionary ${text}`);
    activeLine = true;
  };
  const settle = (text) => {
    stream.write(`${activeLine ? '\r\u001b[2K' : ''}Dictionary ${text}\n`);
    activeLine = false;
  };
  const seconds = (elapsedMs) => `${(elapsedMs / 1000).toFixed(1)}s`;
  const progress = (event) => {
    if (event.type === 'count') {
      const value = event.count === undefined
        ? 'in progress'
        : event.total === undefined ? `${event.count}` : `${event.count} / ${event.total}`;
      const line = `${event.stage}: ${value}`;
      // The completion summary keeps the record count; later phases only update the live line.
      if (event.stage === 'Full SQLite records') finalCount = line;
      live(line);
    } else if (event.type === 'step') {
      const stage = open.at(-1)?.stage;
      live(`${stage ? `${stage}: ` : ''}${event.step} (${event.index} / ${event.total})`);
    } else if (event.type === 'start') {
      open.push({ stage: event.stage, started: performance.now() });
      live(event.stage);
    } else if (event.type === 'complete') {
      const index = open.findLastIndex(({ stage }) => stage === event.stage);
      if (index >= 0) open.splice(index, 1);
      const count = event.stage === 'Full SQLite writing' && finalCount ? `; ${finalCount}` : '';
      settle(`${event.stage}: completed (${seconds(event.elapsedMs)}${count})`);
      if (open.length) live(open.at(-1).stage);
    }
  };
  progress.fail = () => {
    try {
      while (open.length) {
        const { stage, started } = open.pop();
        settle(`${stage}: failed (${seconds(performance.now() - started)})`);
      }
    } catch {}
  };
  return progress;
}
