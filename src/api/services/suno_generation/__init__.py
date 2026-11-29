"""Suno generation (S2b): songs made from a track's plan and lyrics on the user's own Suno credits.

* ``submit.py`` - the request side: render, freeze, queue; dismiss. No call to Suno.
* ``queries.py`` - the read side; "kept" is derived from the track's audio versions.
* ``processor.py`` - the worker side: submit to Suno and poll until the songs settle.
* ``keep.py`` - keeping a song through the one Suno import pipeline.
* ``stream.py`` - listening to a song through Apex.
* ``payload.py`` - the frozen request body, the one definition of its shape.

Only ``processor.py``, ``keep.py`` and ``stream.py`` name the Suno adapter (an architecture test).
"""
