-- Retire the old Last.fm scheduled scrobble job state (replaced by music-listenbrainz, daily at 04:10).
DELETE FROM job_state WHERE job = 'music-lastfm';
DELETE FROM widget_cache WHERE widget = 'music-lastfm';
