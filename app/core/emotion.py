"""Map the available first reply fragment to a device mood, never to a language score."""


def mood(text: str, *, blocked: bool = False) -> str | None:
    if blocked:
        return None
    fragment = text.casefold()
    if any(cue in fragment for cue in ("抱抱", "没关系", "难过", "委屈", "sorry", "it's okay",
                                        "it's ok", "sad", "don't worry", "here for you")):
        return "comforting"
    if any(cue in fragment for cue in ("love", "hug", "爱你", "喜欢你", "想你")):
        return "loving"
    if "?" in fragment or "？" in fragment:
        return "curious"
    if any(cue in fragment for cue in ("!", "！", "happy", "great", "开心", "太棒")):
        return "happy"
    return "neutral"
