from spotify_api import spotify_get

me = spotify_get("https://api.spotify.com/v1/me")
print(me["id"], "|", me.get("display_name"))