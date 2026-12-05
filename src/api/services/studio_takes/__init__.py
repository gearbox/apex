"""Studio shot takes (S4b): the request side, the submitter, and their shared views.

This package is the one place that joins the studio to the generation pipeline, the library's
holds and the library's own delete. ``request.py`` only queues (it never talks to a provider);
``submitter.py`` is what sends a queued take through the ordinary generation path.
"""
