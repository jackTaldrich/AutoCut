"""Editable-timeline exports. Premiere Pro imports Final Cut Pro 7 XML (xmeml) and CMX3600 EDL.
(It does NOT import FCPXML, the Final Cut Pro X format.)"""
import os
import pathlib
from xml.sax.saxutils import escape


def _fps_parts(fps):
    """(timebase, ntsc) for xmeml, e.g. 29.97 -> (30, True)."""
    tb = int(round(fps))
    ntsc = abs(fps - tb) > 0.01
    return tb, ntsc


def _tc(frames, tb):
    f = frames % tb
    s = frames // tb
    return f"{s // 3600:02d}:{(s // 60) % 60:02d}:{s % 60:02d}:{f:02d}"


def write_edl(path, keeps, fps, title="AUTOCUT"):
    tb, _ = _fps_parts(fps)
    lines = [f"TITLE: {title}", "FCM: NON-DROP FRAME", ""]
    rec = 0
    for n, (a, b) in enumerate(keeps, 1):
        sa, sb = round(a * fps), round(b * fps)
        ln = sb - sa
        if ln <= 0:
            continue
        lines.append(f"{n:03d}  AX       AA/V  C        {_tc(sa, tb)} {_tc(sb, tb)} {_tc(rec, tb)} {_tc(rec + ln, tb)}")
        rec += ln
    pathlib.Path(path).write_text("\n".join(lines) + "\n")


def write_xmeml(path, src, keeps, info, name="AutoCut"):
    fps = info["fps"] or 30.0
    tb, ntsc = _fps_parts(fps)
    ntsc_s = "TRUE" if ntsc else "FALSE"
    rate = f"<rate><timebase>{tb}</timebase><ntsc>{ntsc_s}</ntsc></rate>"
    src_frames = int(round(info["duration"] * fps))
    w, h = info.get("width") or 1920, info.get("height") or 1080
    url = "file://localhost" + pathlib.Path(os.path.abspath(src)).as_posix()
    if not url.startswith("file://localhost/"):
        url = "file://localhost/" + url[len("file://localhost"):]
    chans = max(1, min(int(info.get("audio_channels", 2)), 2))

    segs, rec = [], 0
    for a, b in keeps:
        sa, sb = round(a * fps), round(b * fps)
        if sb - sa > 0:
            segs.append((sa, sb, rec, rec + sb - sa))
            rec += sb - sa
    total = rec

    file_full = (
        f'<file id="file-1"><name>{escape(os.path.basename(src))}</name><pathurl>{escape(url)}</pathurl>{rate}'
        f"<duration>{src_frames}</duration><media>"
        f"<video><samplecharacteristics>{rate}<width>{w}</width><height>{h}</height></samplecharacteristics></video>"
        f"<audio><samplecharacteristics><depth>16</depth><samplerate>{info.get('audio_rate', 48000)}</samplerate>"
        f"</samplecharacteristics><channelcount>{chans}</channelcount></audio></media></file>"
    )

    def links(i):
        out = [f"<link><linkclipref>clipitem-v{i}</linkclipref><mediatype>video</mediatype><trackindex>1</trackindex><clipindex>{i}</clipindex></link>"]
        for c in range(1, chans + 1):
            out.append(f"<link><linkclipref>clipitem-a{c}-{i}</linkclipref><mediatype>audio</mediatype><trackindex>{c}</trackindex><clipindex>{i}</clipindex></link>")
        return "".join(out)

    vclips, aclips = [], [[] for _ in range(chans)]
    for i, (sa, sb, ra, rb) in enumerate(segs, 1):
        file_ref = file_full if i == 1 else '<file id="file-1"/>'
        common = f"<enabled>TRUE</enabled><duration>{src_frames}</duration>{rate}<start>{ra}</start><end>{rb}</end><in>{sa}</in><out>{sb}</out>"
        if info["has_video"]:
            vclips.append(f'<clipitem id="clipitem-v{i}"><name>{escape(name)}</name>{common}{file_ref}{links(i)}</clipitem>')
        for c in range(1, chans + 1):
            ref = file_ref if (i == 1 and not info["has_video"] and c == 1) else '<file id="file-1"/>'
            aclips[c - 1].append(
                f'<clipitem id="clipitem-a{c}-{i}"><name>{escape(name)}</name>{common}{ref}'
                f"<sourcetrack><mediatype>audio</mediatype><trackindex>{c}</trackindex></sourcetrack>{links(i)}</clipitem>")

    video_xml = ""
    if info["has_video"]:
        video_xml = (f"<video><format><samplecharacteristics>{rate}<width>{w}</width><height>{h}</height>"
                     f"<anamorphic>FALSE</anamorphic><pixelaspectratio>square</pixelaspectratio><fielddominance>none</fielddominance>"
                     f"</samplecharacteristics></format><track>{''.join(vclips)}</track></video>")
    audio_xml = ("<audio><numOutputChannels>2</numOutputChannels><format><samplecharacteristics><depth>16</depth>"
                 f"<samplerate>{info.get('audio_rate', 48000)}</samplerate></samplecharacteristics></format>"
                 + "".join(f"<track>{''.join(t)}</track>" for t in aclips) + "</audio>")

    xml = ('<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE xmeml>\n<xmeml version="4">'
           f'<sequence id="sequence-1"><name>{escape(name)}</name><duration>{total}</duration>{rate}'
           f"<timecode>{rate}<string>00:00:00:00</string><frame>0</frame><displayformat>NDF</displayformat></timecode>"
           f"<media>{video_xml}{audio_xml}</media></sequence></xmeml>\n")
    pathlib.Path(path).write_text(xml, encoding="utf-8")
