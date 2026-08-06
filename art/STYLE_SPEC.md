# Art style specification

Measured off `com.langly.edmd` 2.0.2's shipped assets, not described from
memory. These are the numbers a generated replacement has to hit for "same
style" to mean something checkable rather than a matter of taste.

Sampling: every opaque pixel (alpha > 200), hues bucketed at 30 degrees,
luminance as Rec.709 with the 5th / 50th / 95th percentiles reported.

## Class A: map tiles

| | island | city | town |
|---|---|---|---|
| Size | 500x500 | 500x500 | 500x500 |
| Mode | RGBA | RGBA | RGBA |
| Alpha coverage | 11.5% | 21.2% | 18.7% |
| Luminance p5 / p50 / p95 | 101 / 196 / 225 | 82 / 156 / 245 | 78 / 146 / 217 |
| Dominant hues | 60, 150, 90, 120, 180 | neutral, 60, 180, 0, 30 | 60, neutral, 0, 180, 90 |

**Rules this implies.**

1. **No true black.** The 5th percentile never drops below 78. Shadows are
   mid-tone, which is what produces the airbrushed, soft-rendered feel. A
   generator left unconstrained will crush shadows to 0 and instantly read as a
   different style.
2. **High key.** The 95th percentile sits at 217-245: near-white highlights on
   every tile.
3. **Small subject, big empty canvas.** 11-21% coverage. The tile floats in a
   500x500 frame with generous margin; it is never cropped to its own bounds.
4. **Palette.** Yellow-green land (hue 60-120), teal water (180), warm neutral
   architecture. Water is always present as the tile's base.
5. **Isometric projection**, camera high and fixed, consistent across the set.

## Class B: characters

| | Langly (calm) |
|---|---|
| Size | 1320x2120 RGBA |
| Alpha coverage | **4.9%** |
| Luminance p5 / p50 / p95 | 45 / 204 / 251 |
| Dominant hues | 300, 240, 210, 180, 270 |

The 4.9% coverage is the detail that matters: the character occupies a small
part of a very tall canvas and is **positioned within it**, not cropped to fit.
Every pose in a set must land in the same place in frame or the character
appears to jump between emotions. Median luminance 204 with highlights at 251:
these are pale, glossy, back-lit renders.

## Class C: scene backgrounds

| | kitchen_bg |
|---|---|
| Size | 1920x1080, fully opaque |
| Luminance p5 / p50 / p95 | 187 / 222 / 245 |

p5 of 187 means there is **no dark region at all**. These sit behind UI and are
blurred in use, so they are deliberately washed out. Generating a normally
exposed room here would fight every card and button placed on top of it.

## The QC gate

Because the spec is numeric, a generated candidate can be checked rather than
eyeballed. Tolerances, per class:

* alpha coverage within +/- 4 points of the class range
* luminance p5 not below the class floor (78 tiles, 45 characters, 187 backgrounds)
* luminance p95 within 217-251
* at least three of the five dominant hue buckets present
* exact output dimensions, RGBA preserved

A candidate that fails is regenerated rather than shipped. This is the same
generate -> gate -> retry shape as the tutor graph: the gate is what makes the
requirement enforceable.
