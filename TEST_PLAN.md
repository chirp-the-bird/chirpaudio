# Audacity Test Plan for Audio Quality Metrics

Create one clean baseline clip, then produce one derived file per target metric/flag. Use explicit names such as `test_01_low_crest.wav`, `test_05_attenuated_clip.wav`, and `test_10_phase_cancel_severe.wav`.

## General Setup

1. Start with a 20-40 second stereo WAV clip with speech and music.
2. In Audacity, duplicate the track before each test variant.
3. Apply only the edits for one target metric per file.
4. Export as 48 kHz, 16-bit PCM WAV (stereo).
5. Keep one untouched baseline file for side-by-side metric comparison.

## Audio Quality Test File Creation (Dependency-Oriented Order)

1. Surviving digital clipping evidence (`digital_clipping_present`)
a. Increase level with Amplify until clear digital clipping is present.
b. Export without attenuation, limiting, or cleanup.
c. Expected: non-zero `hard_clip_count` and/or `hard_clip_run_count`, or `true_peak >= 0 dBTP`, and `digital_clipping_present = true`.

2. Low crest factor (`crest_factor_db`)
a. Apply strong compression (low threshold, high ratio, short attack, medium release).
b. Add makeup gain so average loudness rises while peaks remain constrained.
c. Export.
d. Expected: `crest_factor_db` decreases versus baseline and lands below `9 dB` for a clear low-crest positive test (below `8 dB` is a very strong case).

3. Near-ceiling occupancy (`near_ceiling_percent`)
a. Normalize/amplify so many peaks sit close to full scale without necessarily hard clipping.
b. Use dense sections such as a chorus or compressed speech/music bed.
c. Export.
d. Expected: `near_ceiling_percent` increases versus baseline.

4. True-peak stress (`true_peak`, `true_peak_clip_events`)
a. Create a very hot limited master near 0 dBFS.
b. Encode to a lossy format such as AAC or MP3, then decode back to WAV.
c. Optionally upsample before analysis if your chain supports it.
d. Expected: `true_peak` approaches or exceeds 0 dBTP in some cases and `true_peak_clip_events` can increase.

5. Attenuated clipping-like flat tops (`attenuated_clipping_like_suspected`)
a. Amplify until the waveform is clearly clipped and flat-topped.
b. Then reduce the whole track by a few dB using negative Amplify gain.
c. Do not apply a limiter after attenuation.
d. Export.
e. Expected: no surviving digital clipping, but non-trivial `clipping_like_flat_top_run_count` and `attenuated_clipping_like_suspected = true`.

6. Hard-limited flat tops (`hard_limited_flat_top_suspected`)
a. Use a clean or moderately compressed source.
b. Drive into a hard or brickwall limiter with ceiling below full scale, for example `-1 dB` to `-3 dB`.
c. Push enough input gain to create shaved or shelf-like peaks without sample clipping.
d. Export.
e. Expected: non-trivial `limited_like_flat_top_run_count` and `hard_limited_flat_top_suspected = true`.

7. Limiter pressure score (`limiter_pressure_score`)
a. Start from a hot or compressed version.
b. Apply limiter output around `-1 dB` with enough drive to keep signal close to ceiling.
c. Export.
d. Expected: elevated `limiter_pressure_score`, often with elevated `near_ceiling_percent`.

8. Limiter abuse suspected (`limiter_abuse_suspected`)
a. Start from the limiter-pressure variant.
b. Increase limiter drive further so dynamics are heavily crushed.
c. Keep output ceiling near `-1 dB`.
d. Export.
e. Expected: `limiter_abuse_suspected = true`, typically with low crest factor and elevated near-ceiling behavior.

9. Stereo imbalance (`stereo_imbalance_suspected`, `stereo_imbalance_severe`)
a. Split stereo to dual mono channels.
b. Reduce one channel by about 2 dB for a warning-level case.
c. Reduce one channel by about 4 dB for a severe case.
d. Recombine and export as stereo.
e. Expected: `lr_balance_db > 1.5` for warning-level imbalance, and larger values for severe imbalance.

10. Phase cancellation (`phase_cancellation_suspected`, `phase_cancellation_severe`)
a. Duplicate the stereo track.
b. Invert polarity on one channel, or one side of the stereo pair.
c. Mix back to stereo.
d. Export a warning-level version and a more extreme severe version.
e. Expected: lower `phase_correlation` and more negative `mono_loss_db`; the severe case should approach `< -0.30` phase correlation and/or `<= -6 dB` mono loss.

## Quick Validation Workflow

1. Run baseline first and save all metrics.
2. Run each derived test and compare only the intended metric/flag deltas.
3. If a target does not trigger, increase processing intensity in small steps and re-export.
