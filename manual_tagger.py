import os
from pathlib import Path
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, USLT
import mutagen.id3

def read_tags(path: str):
    f = MutagenFile(path)
    res = {
        "title": "",
        "artist": "",
        "album": "",
        "lyrics": ""
    }
    
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        res["title"] = audio.get("title", [""])[0]
        res["artist"] = audio.get("artist", [""])[0]
        res["album"] = audio.get("album", [""])[0]
        res["lyrics"] = audio.get("lyrics", [""])[0]
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags:
            res["title"] = audio.tags.get("TIT2", TIT2(encoding=3, text=[""])).text[0]
            res["artist"] = audio.tags.get("TPE1", TPE1(encoding=3, text=[""])).text[0]
            res["album"] = audio.tags.get("TALB", TALB(encoding=3, text=[""])).text[0]
            
            uslt_frames = [frame for frame in audio.tags.values() if isinstance(frame, USLT)]
            if uslt_frames:
                res["lyrics"] = uslt_frames[0].text
    
    return res

def write_tags(path: str, data: dict):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        audio["title"] = [data.get("title", "")]
        audio["artist"] = [data.get("artist", "")]
        audio["album"] = [data.get("album", "")]
        audio["lyrics"] = [data.get("lyrics", "")]
        audio.save()
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        
        audio.tags.add(TIT2(encoding=3, text=data.get("title", "")))
        audio.tags.add(TPE1(encoding=3, text=data.get("artist", "")))
        audio.tags.add(TALB(encoding=3, text=data.get("album", "")))
        
        audio.tags.delall("USLT")
        audio.tags.add(USLT(encoding=3, lang='eng', desc='', text=data.get("lyrics", "")))
        audio.save()

from mutagen.flac import Picture
from mutagen.id3 import APIC

def get_cover(path: str):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        if audio.pictures:
            return audio.pictures[0].data, audio.pictures[0].mime
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags:
            for tag in audio.tags.values():
                if isinstance(tag, APIC):
                    return tag.data, tag.mime
    return None, None

def set_cover(path: str, image_bytes: bytes, mime_type: str):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        pic = Picture()
        pic.type = 3 # Cover (front)
        pic.mime = mime_type
        pic.desc = 'Cover'
        pic.data = image_bytes
        audio.clear_pictures()
        audio.add_picture(pic)
        audio.save()
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("APIC")
        audio.tags.add(
            APIC(
                encoding=3, # utf-8
                mime=mime_type,
                type=3, # front cover
                desc='Cover',
                data=image_bytes
            )
        )
        audio.save()
