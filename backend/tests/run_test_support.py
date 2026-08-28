from backend.core.runs.timeline import build_terminal_snapshot


def finish_repository_run(repository, run_id, status, error=None):
    run = repository.get_run(run_id)
    events = repository.read_events(run_id)
    timeline_snapshot, terminal_event = build_terminal_snapshot(
        run,
        events,
        status,
        error,
    )
    return repository.finish_run(
        run_id,
        status,
        error,
        timeline_snapshot=timeline_snapshot,
        terminal_event=terminal_event,
    )
