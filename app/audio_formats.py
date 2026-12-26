from pathlib import Path


AUDIO_EXTS = {".flac", ".mp3", ".m4a", ".ogg", ".opus", ".aac", ".wav", ".aif", ".aiff"}
LYRIC_EXTS = (".lrc", ".txt")


def lyrics_sidecar_paths(audio_path: Path) -> tuple[Path, ...]:
    # Replace only the audio extension so periods in the track name survive.
    return tuple(audio_path.with_suffix(extension) for extension in LYRIC_EXTS)
