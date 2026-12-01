from multiprocessing import freeze_support

freeze_support()

from gazecut.cli import main  # noqa: E402

raise SystemExit(main())
