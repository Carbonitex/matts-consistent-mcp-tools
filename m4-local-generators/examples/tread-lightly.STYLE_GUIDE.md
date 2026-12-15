# Tread Lightly — art style guide

**One line:** cartoon military with toy charm — chunky painted-plastic tanks on simplified, sunny, slightly
saturated natural landscapes. Think a well-loved toy box left out on a real hillside, not a gritty war game.

## Palette
| Role | Colours (sRGB) |
|---|---|
| Team 1 (warm) | `#f0582a` tangerine-red |
| Team 2 (cool) | `#2f86f0` toy blue |
| Neutral paint | cream `#f3ecd8`, khaki `#b7a37a`, olive `#6e7a4c`, gunmetal `#3b3f47`, brass `#d6a84a` |
| Sand / dunes | `#e6cf9c` warm biscuit, ripples a touch darker |
| Grass | `#6fa64a` → `#9ab64e` (sunny, yellow-green, never blue-green) |
| Dirt | `#a98a66` milk-chocolate |
| Rock | `#b4aca0` warm grey with a faint lilac shadow |
| Snow | `#f4f7fb`, shadows `#c9d8ec` |
| Water | shallow `#52c7c9` teal → deep `#1f6f9a` |
| Ink (icon outlines) | `#2a2118` dark warm brown, never pure black |

## Lighting
Soft late-morning sun from the upper left, warm key, cool sky fill. Shadows are soft and coloured, never
black. Generated textures must be **flat-lit albedo**: no baked directional shadow, no specular glints, no
vignette, so the engine's light reads right from any angle.

## Per-category rules
- **Ground (tileable, 1024²):** top-down, flat-lit, painterly-but-clean, readable at 1 tile ≈ 7 m. Low-to-mid
  contrast, medium-size features (ripples, tufts, pebbles), no single standout feature that betrays tiling.
- **Surfaces (tileable, 512²):** prop/tank materials (rock, planks, concrete, bark, foliage, painted metal,
  rubber tread). Flat-lit and *mostly neutral*: the engine rescales each texture to the vertex paint colour,
  so the texture supplies grain and value variation; hue comes from the palette.
- **Emblems / decals (alpha):** bold, simple, two or three flat colours (cream, ink, one accent), thick
  rounded shapes, stencil or sticker feel. Must read at 32 px on a moving tank.
- **Effects (alpha, 256²):** cartoon shapes: puffy cumulus smoke balls, star-burst flashes, chunky sparks.
  White/greyscale where the engine tints them.
- **UI icons (alpha, 256²):** chunky sticker badges: thick `#2a2118` outline, flat cel shading with one soft
  highlight, single centred subject filling ~80% of the frame, transparent background, no text.

## Materials (surface textures: `surf.*`, one per material key)
The texturing pass gives every model surface a **material key** (`src/render/art/materialKeys.ts`: paint,
metal.panel, wood.plank, stone.block, brick, sandbag, canvas, roof.slate, adobe, sandstone, metal.aluminium …).
Each key is one tileable 512² layer sampled triplanar in the toy material. Rules on top of the `surf` style:
- **Neutral and light:** generate near-grey (or the material's natural light tone); the engine divides each
  texture by its own mean and multiplies by the part's vertex paint, so the texture contributes *structure and
  value*, never the hue. Team red/blue never comes from a texture.
- **Dark = recessed:** seams, mortar, gaps and grooves darker; rivets, ridges and raised grain lighter (bump is
  derived from luminance on the High tier).
- **Calm, chunky detail:** features readable at 1 tile ≈ 1–2.5 m (see `scale` per key), 4–12 structural
  units per tile (bricks / planks / panels), no single standout feature that betrays tiling.
- **Matte by default:** gloss is a per-key engine parameter (painted metal, aluminium, glass, water get a little
  sheen); never paint highlights or reflections into the texture.
- **Structured keys** (panels, bricks, blocks, planks, tiles) also have a procedural layer
  (`src/render/art/surfaceArt.ts`). Ship generated art only when it beats the procedural one on regularity and
  calm; otherwise leave the key without a file.

## Do
- Rounded, chunky, friendly shapes; oversized parts; toy proportions.
- Saturated but sunny colour; soft coloured shadows.
- Keep backgrounds of alpha assets fully transparent.

## Don't
- No photoreal grit, blood, skulls, real insignia, national flags, real-world unit markings or swastika-like
  shapes; no text or lettering (except the wordmark).
- Nothing resembling brains in glass domes, or any existing game's tanks, logos or characters.
- No baked lighting or heavy vignettes in textures; no visible seams in tileables.

## Prompt style blocks (machine-parsed by `scripts/assets.ts`)
The composed prompt is `prefix + subject + suffix`. Edit the look here, not per entry.

```style ground
prefix: Seamless tileable top-down ground texture for a stylised cartoon 3D game, viewed straight down, flat even lighting with no cast shadows and no highlights.
suffix: Hand-painted stylised look, clean simplified shapes, soft painterly detail, slightly saturated sunny colours, uniform density across the whole image, no single focal feature, edge-to-edge seamless pattern.
```

```style surf
prefix: Seamless tileable material texture swatch for a stylised toy-like 3D game, flat orthographic front view, flat even lighting with no shadows.
suffix: Stylised hand-painted game texture, clean chunky shapes, gentle value variation, mostly neutral colour, uniform density, edge-to-edge seamless, no objects, no text.
```

```style decal
prefix: Single bold emblem sticker for a toy tank, centred on a transparent background:
suffix: Flat vector sticker style, thick rounded shapes, cream and dark brown ink with one accent colour, crisp clean edges, symmetric and simple, no text, no letters, no numbers.
```

```style fx
prefix: Single cartoon game effect sprite centred on a transparent background:
suffix: Stylised cel-shaded, bold simple shape, edges fading softly to transparent, nothing else in frame, no text.
```

```style icon
prefix: Chunky sticker-style game UI icon, single centred subject on a transparent background:
suffix: Thick dark brown outline, flat cel shading with one soft highlight, bright cheerful toy colours, bold readable silhouette filling most of the frame, no background shape, no text, no letters, no numbers.
```

```style ui
prefix: Cheerful cartoon game title logo on a transparent background:
suffix: Bold sticker style, thick dark brown outlines, flat cel shading, crisp clean edges, nothing else in frame.
```

```style env
prefix: Seamless tileable sky texture for a stylised cartoon game:
suffix: Soft cel-shaded cartoon style, simple rounded shapes, edge-to-edge seamless.
```
