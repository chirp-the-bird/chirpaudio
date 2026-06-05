# Audio Analysis Reference

This document describes the audio-analysis measurements used by ChirpAudio's analyzer logic. It is intentionally focused on signal analysis concepts and metric interpretation rather than Twitch- or WSGI-specific behavior.

## Scope

The analyzer currently measures:
- RMS average level
- RMS peak level
- RMS dynamic range
- Sample-level hard clipping
- Integrated loudness (LUFS)
- Loudness range (LRA)
- True peak and true-peak clip events
- Optional quality diagnostics for:
  - surviving digital clipping evidence
  - low crest factor and near-ceiling occupancy
  - flat-top waveform suspicion (clipping-like and limited-like)
  - limiter pressure / limiter abuse suspicion
  - stereo phase / mono compatibility risk
  - left/right channel imbalance

## Measurement Families

### 1. RMS Measurements

#### RMS Average Level
- Description: Average signal power over the analyzed sample, reported in dBFS.
- Purpose: Indicates general loudness/energy of the sample.
- Confidence: High.
- Desired range: Content-dependent. For live spoken-content streams, a practical broad range is roughly `-40 dBFS` to `-10 dBFS`.
- Interpretation:
  - Lower values indicate quieter audio.
  - Higher values indicate stronger average signal.
  - Should be interpreted alongside LUFS, not alone.

#### RMS Peak Level
- Description: Highest absolute sample amplitude in the analyzed sample, reported in dBFS.
- Purpose: Shows how close the waveform comes to full-scale sample peak (0 dBFS).
- Confidence: High.
- Important details:
  - Sample peak is not the same as true peak.
  - Sample peaks can miss inter-sample overs that true peak may reveal.
- Interpretation:
  - Near `0 dBFS` indicates potential clipping risk.
  - Values above about `-3 dBFS` merit review depending on content.

#### RMS Dynamic Range
- Description: `RMS Peak Level - RMS Average Level`.
- Purpose: Quick indicator of short-sample headroom and dynamics compression.
- Confidence: Medium to high.
- Important details:
  - Useful as a quick proxy, but not equivalent to LRA.
  - In the current implementation, this is numerically identical to `crest_factor_db` because both are computed as `peak_db - avg_db`.
  - Strongly content-dependent.
- Interpretation:
  - Larger values usually indicate more transient headroom.
  - Smaller values may indicate compression, limiting, or dense program material.

### 2. Loudness Measurements

#### Integrated Loudness (LUFS)
- Description: ITU/EBU-style integrated loudness over the sample.
- Source: ffmpeg `ebur128`.
- Purpose: Perceived loudness estimate over time.
- Confidence: High.
- Desired range: Content-dependent. A broad streamer-safe range is roughly `-35 LUFS` to `-14 LUFS`, while many voice-forward mixes land in a tighter band such as `-24` to `-14 LUFS`.
- Interpretation:
  - Lower values are quieter.
  - Higher values are louder and may approach clipping/over-limiting if paired with low headroom.

#### Loudness Range (LRA)
- Description: Loudness Range in LU from ffmpeg `ebur128`.
- Source: ffmpeg `ebur128`.
- Purpose: Indicates perceived dynamic spread/compression.
- Confidence: High.
- Interpretation:
  - Higher values indicate more dynamic variation.
  - Lower values suggest more uniform or compressed loudness.
- Important details:
  - Short samples can limit how representative LRA is.

#### True Peak
- Description: Estimated inter-sample true peak from ffmpeg `ebur128`.
- Source: ffmpeg `ebur128`.
- Purpose: Detects clipping risk missed by sample peak alone.
- Confidence: High.
- Desired range:
  - Preferred safety margin: below about `-1 dBTP`.
- Interpretation:
  - `>= 0 dBTP`: clipping/over risk.
  - `-1 dBTP` to `0 dBTP`: near limit.
  - Below `-1 dBTP`: generally safer headroom.

#### True-Peak Clip Events
- Description: Count of ffmpeg `TPK` lines at or above `0 dBTP`.
- Purpose: Flags repeated true-peak overload events.
- Confidence: Medium to high.
- Important details:
  - Not directly equivalent to sample hard-clip count.

### 3. Clipping Measurements

Note: Sample hard-clips and true-peak clip events measure different aspects of the audio. **Sample hard-clips** detect clips *already present* in the captured PCM (16-bit integer boundaries). **True Peak clips** detect clips that would occur *after* the signal is reconstructed at playback (using oversampling filters). True Peak is a predictive estimate of the reconstructed waveform size after digital to audio conversion and is the more important metric. An audio sample with sample hard-clips but no true-peak clips still poses risk; an audio sample with true-peak clips is undesirable and can be dangerous, degrading listener experience and potentially damaging downstream equipment.

#### Sample Hard-Clip Count
- Description: Number of PCM samples at full-scale limits (`>= 32767` or `<= -32768` for int16).
- Purpose: Detects explicit hard clipping in captured PCM.
- Confidence: High.
- Interpretation:
  - Any non-zero count merits review.
  - Consecutive runs are more suspicious than isolated hits.

#### Hard-Clip Runs
- Description: Runs of three or more consecutive hard-clipped samples.
- Purpose: Stronger indicator of flattened waveform tops/bottoms.
- Confidence: High.
- Interpretation:
  - More meaningful than isolated clipped samples for identifying upstream clipping.

### 4. Audio Quality Diagnostics

These diagnostics are heuristic and should be presented as indicators, not absolute diagnoses.

#### 4.1 Surviving Digital Clipping Evidence
- Description: Boolean warning derived from hard-clip runs, hard-clip percentage, true peak at/above `0 dBTP`, or true-peak clip events.
- Purpose: Flag clipping evidence that still survives in the analyzed PCM/audio stream.
- Confidence: Moderate to high.
- Current trigger logic:
  - any hard-clip run, or
  - hard-clip percent `>= 0.001%`, or
  - true peak `>= 0 dBTP`, or
  - non-zero true-peak clip events
- Interpretation:
  - Strong warning that explicit digital clipping or true-peak overload is still present in the delivered signal.

#### 4.2 Crest Factor
- Description: `peak_db - avg_db` using sample peak and RMS average.
- Purpose: Estimates transient headroom and whether dynamics processing is flattening peaks.
- Confidence: Medium.
- Interpretation:
  - `>= 12 dB`: often healthy transient range for mixed speech/music content.
  - `9-12 dB`: moderate compression/limiting may be present.
  - `< 9 dB`: low crest factor; peak shaving/limiting is likely.
  - `< 8 dB`: very low crest factor and can contribute to limiter-abuse detection when near-ceiling occupancy is also elevated.
- Important details:
  - In the current implementation, this is numerically identical to RMS Dynamic Range.
  - Content matters. Speech plus game audio can naturally vary a lot.

#### 4.3 Near-Ceiling Sample Occupancy
- Description: Percentage of samples at or above `95%` full scale.
- Purpose: Detects waveform spending unusual time near the ceiling.
- Confidence: Medium.
- Threshold used:
  - Internal threshold reference: `>= 0.03%` can contribute to limiter-abuse suspicion.
- Interpretation:
  - Persistent non-trivial occupancy near full scale suggests aggressive limiting or clipping risk.

#### 4.4 Interpreting Flat-Top Warnings (Context Matters)
Flat-top waveform patterns can indicate attenuated upstream clipping or aggressive hard limiting, but they are not always defects. In some content, these shapes may be intentional sound design (for example distorted guitar, saturated drums, EDM bus processing, synth/fuzz effects, or deliberate clipping-style coloration).

#### 4.5 Clipping-Like Flat-Top Runs
- Description: Runs of same-polarity peak samples near a channel's own local maximum whose amplitude spread is extremely small.
- Purpose: Detect peak plateaus that resemble clipped waveform tops even when the final signal has been attenuated below `0 dBFS`.
- Confidence: Moderate.
- Important details:
  - Relative-to-peak heuristic, not full-scale-only.
  - Intended to catch attenuated upstream clipping or other sub-ceiling flat-top damage.
- Interpretation:
  - Repeated non-trivial runs suggest peak damage that is no longer visible through true peak or hard-clip counts alone.

#### 4.6 Limited-Like Flat-Top Runs
- Description: Runs of same-polarity peak samples near a channel's local maximum whose amplitude spread is small enough to resemble shaved or shelf-like peaks, but not as flat/exact as clipping-like runs.
- Purpose: Detect aggressive peak shaving / hard limiting behavior.
- Confidence: Moderate.
- Important details:
  - Also relative-to-peak.
  - Uses broader spread tolerance than clipping-like flat-top runs.
- Interpretation:
  - Persistent runs, especially with low crest factor, suggest strong hard limiting or peak shaving.

#### 4.7 Attenuated Clipping-Like Suspected
- Description: Boolean warning based on clipping-like flat-top runs when surviving digital clipping evidence is absent.
- Purpose: Flag waveform damage consistent with upstream clipping that has later been attenuated.
- Confidence: Moderate.
- Interpretation:
  - Useful when the audible damage remains, but the delivered file no longer contains literal `0 dBFS` clip samples.

#### 4.8 Hard-Limited Flat-Top Suspected
- Description: Boolean warning based on limited-like flat-top runs together with low crest factor or a non-trivial limiter pressure score.
- Purpose: Flag peak-shaved material more consistent with aggressive hard limiting than literal clipping.
- Confidence: Moderate.
- Interpretation:
  - Indicates a flattened or shelf-like waveform top likely caused by limiter action or heavy peak control rather than surviving digital overs.

#### 4.9 Limiter Pressure Score
- Description: Heuristic score from `0` to `100` derived from:
  - crest deficit
  - near-ceiling occupancy
  - hard-clip run occupancy
- Purpose: Continuous severity indicator for limiter/ceiling stress.
- Confidence: Medium.
- Threshold used:
  - `>= 60`: currently treated as strong over-limiting suspicion.
- Interpretation:
  - Low score: little evidence of limiter stress.
  - High score: waveform resembles aggressively constrained material.

#### 4.10 Limiter Abuse Suspected
- Description: Boolean warning derived from crest factor, near-ceiling occupancy, and limiter pressure score.
- Purpose: Flag likely over-limiting.
- Confidence: Moderate.
- Current trigger logic:
  - crest factor below `8 dB` with near-ceiling occupancy `>= 0.03%`, or
  - limiter pressure score `>= 60`
- Interpretation:
  - Intended as a streamer-facing warning, not a proof of limiter misuse.

### 5. Stereo Integrity Measurements

#### Left Channel RMS / Right Channel RMS
- Description: Per-channel RMS level in dBFS.
- Purpose: Measures overall per-channel level balance.
- Confidence: High.
- Interpretation:
  - Large difference suggests panning error, channel imbalance, or routing issue.

#### L/R Balance Difference
- Description: Absolute dB difference between left and right channel RMS.
- Purpose: Detects persistent channel loudness mismatch.
- Confidence: High.
- Recommended thresholds:
  - `<= 1.5 dB`: normal
  - `> 1.5 dB`: warning
  - `> 3.0 dB`: severe warning
- Interpretation:
  - A small difference is normal.
  - Persistent larger differences are often undesirable for voice/game content unless intentional.

#### Stereo Phase Correlation
- Description: Correlation coefficient between left and right channels from `-1` to `+1`.
- Purpose: Detects anti-phase behavior and mono compatibility risk.
- Confidence: Medium to high.
- Recommended thresholds:
  - `>= +0.20`: generally safe
  - `-0.10` to `+0.20`: caution / wide stereo or decorrelated content
  - `< -0.10`: warning
  - `< -0.30`: severe warning
- Interpretation:
  - `+1`: highly in-phase
  - `0`: weak correlation
  - negative values: growing anti-phase risk

#### Mono Fold-Down Loss
- Description: RMS loss in dB when folding stereo to mono using `(L + R) / 2`, referenced against the louder channel RMS.
- Purpose: Estimates practical mono cancellation risk.
- Confidence: Medium to high.
- Recommended thresholds:
  - `>= -3 dB`: normal
  - `< -3 dB`: warning
  - `<= -6 dB`: severe warning
- Interpretation:
  - More negative values indicate stronger destructive interference when summed to mono.

#### Phase Cancellation Suspected
- Description: Boolean warning derived from negative phase correlation or significant mono fold-down loss.
- Purpose: Flag mono compatibility problems.
- Confidence: Moderate.
- Current trigger logic:
  - phase correlation `< -0.10`, or
  - mono fold-down loss `<= -3 dB`
- Severe trigger:
  - phase correlation `< -0.30`, or
  - mono fold-down loss `<= -6 dB`

## Confidence Guidance

- High confidence:
  - RMS, peak, sample clipping, LUFS, LRA, true peak, channel RMS imbalance
- Medium to high confidence:
  - mono fold-down loss, phase correlation
- Moderate confidence:
  - limiter abuse suspicion, flat-top clipping/limiting suspicion, phase cancellation warning

## Important Limitations

1. Short samples may not represent the full stream mix behavior.
2. Heuristic quality diagnostics depend on content type.
3. Dense music, intentional stereo widening, or creative effects can trigger warnings without indicating a defect.
4. Boolean quality warnings should be presented as likely issues, not definitive diagnoses.
5. Sample peak and true peak are not interchangeable measurements.

## Recommended UI Concepts

If rendered visually, the following map well to meters:
- Clipping Risk meter
- Limiter Pressure meter
- Stereo Phase meter (`-1` to `+1`)
- Mono Compatibility Loss meter (`0` to `-12 dB`)
- L/R Balance Difference meter centered on `0 dB`

## Future Extensions

Possible future measurements that remain reasonably actionable:
- per-channel loudness history over time windows
- silence/gate-pumping indicators with cautionary language
- frequency-weighted noise-floor trends
- channel correlation stability over short windows instead of single whole-sample correlation
