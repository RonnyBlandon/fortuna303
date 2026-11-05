if __name__ == "__main__":
    if __package__:
        from .bootstrap import run_job
    else:
        from bootstrap import run_job

    raise SystemExit(run_job("funtions_panel_user", "history_and_profit"))
