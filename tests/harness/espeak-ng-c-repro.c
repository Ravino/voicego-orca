// espeak-ng-c-repro.c — standalone repro for the espeak-ng stateful silence.
//
// Drives libespeak-ng directly (no Go, no plugin, no voicego, no SSIP).
// Mimics the canonical Orca pattern: SetVoiceByName + SetParameter (RATE,
// PITCH, VOLUME, RANGE) + Synthesize, alternating ru↔en, N iterations.
//
// Capture: SetSynthCallback receives PCM frames; we accumulate per-iter
// max-absolute-amplitude. If maxAbs < silence_threshold → SILENT.
//
// Verdict: silence reproduces here = it's libespeak-ng 1.52 itself. Silence
// does NOT reproduce here = something in the Go plugin's path causes it.
//
// Build:
//   gcc -O2 -Wall -Wextra espeak-ng-c-repro.c -lespeak-ng -o espeak-ng-c-repro
// Run:
//   ./espeak-ng-c-repro N
//     where N = number of iterations (default 100).

#include <espeak-ng/speak_lib.h>
#include <espeak-ng/espeak_ng.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>

static int g_max_abs_iter = 0;       // reset every iteration
static int g_total_samples_iter = 0; // reset every iteration

static int synth_cb(short *wav, int numsamples, espeak_EVENT *events) {
    (void)events;
    if (wav == NULL) {
        // end-of-synth — espeak-ng signals NULL to indicate stream done
        return 0;
    }
    g_total_samples_iter += numsamples;
    for (int i = 0; i < numsamples; i++) {
        int a = wav[i] < 0 ? -wav[i] : wav[i];
        if (a > g_max_abs_iter) g_max_abs_iter = a;
    }
    return 0;
}

int main(int argc, char **argv) {
    int N = (argc >= 2) ? atoi(argv[1]) : 100;
    if (N <= 0) N = 100;

    // Use system data path. Debian 13: /usr/lib/x86_64-linux-gnu/espeak-ng-data
    const char *data_path = "/usr/lib/x86_64-linux-gnu/espeak-ng-data";

    espeak_ng_InitializePath(data_path);  // returns void in 1.52

    // Initialize: AUDIO_OUTPUT_RETRIEVAL gives us per-callback PCM frames.
    // 22050 Hz mono S16LE.
    espeak_AUDIO_OUTPUT mode = AUDIO_OUTPUT_SYNCHRONOUS;
    int sample_rate = espeak_Initialize(mode, 0 /*buflength*/, NULL /*path*/, 0 /*options*/);
    if (sample_rate <= 0) {
        fprintf(stderr, "espeak_Initialize FAILED, returned %d\n", sample_rate);
        return 2;
    }

    espeak_SetSynthCallback(synth_cb);

    // Canonical Orca-like text per language.
    const char *ru_text = "Привет проверка одного двух трёх четырёх пяти";
    const char *en_text = "Hello testing one two three four five";

    // Voice names used by voicegod plugin (catalog display names).
    // Owner's empirical finding: -v Russian → silent on CLI. We test BOTH
    // display name AND BCP-47 form so the answer is decisive either way.
    const char *ru_voice_display = "Russian";
    const char *en_voice_display = "English";
    const char *ru_voice_bcp47   = "ru";
    const char *en_voice_bcp47   = "en";

    printf("=== espeak-ng C repro — libespeak-ng 1.52.0 ===\n");
    printf("data_path = %s, sample_rate = %d\n", data_path, sample_rate);
    printf("N = %d iterations\n\n", N);

    int silence_first_seen = -1;
    int silence_threshold = 100;  // RMS-equivalent: anything below 100 max-abs is silence
    int min_samples = 200;        // expect at least 200 samples for non-empty text

    for (int i = 1; i <= N; i++) {
        const char *voice_name;
        const char *text;
        if (i % 2 == 1) {
            // Try BOTH display name and BCP-47 forms — bisect inside the loop too.
            // For odd iters, alternate which form we use across passes.
            voice_name = (i / 2 % 2 == 0) ? ru_voice_display : ru_voice_bcp47;
            text = ru_text;
        } else {
            voice_name = (i / 2 % 2 == 0) ? en_voice_display : en_voice_bcp47;
            text = en_text;
        }

        espeak_ng_STATUS vst = espeak_ng_SetVoiceByName(voice_name);
        if (vst != ENS_OK) {
            // For BCP-47 lang code, espeak_ng_SetVoiceByName returns OK even if it
            // walks the lang tree; for unknown names returns ENS_VOICE_NOT_FOUND.
            // Don't abort — log and continue.
            fprintf(stderr, "  iter %d: SetVoiceByName(%s) status=%d\n", i, voice_name, (int)vst);
        }

        // Mimic voicegod plugin's per-iter SetParameter calls (the suspected
        // cause of state corruption).
        espeak_ng_SetParameter(espeakRATE,   175, 0);   // wpm; default ~175
        espeak_ng_SetParameter(espeakPITCH,   50, 0);   // 0..100; default 50
        espeak_ng_SetParameter(espeakVOLUME, 100, 0);   // 0..200; default 100
        espeak_ng_SetParameter(espeakRANGE,   50, 0);   // 0..100; default 50

        g_max_abs_iter = 0;
        g_total_samples_iter = 0;

        // SYNCHRONOUS Synthesize: callback fires for every audio chunk produced.
        espeak_ng_STATUS sst = espeak_ng_Synthesize(
            text, strlen(text) + 1, 0 /*position*/,
            POS_CHARACTER, 0 /*end_position*/, espeakCHARS_UTF8,
            NULL /*unique_identifier*/, NULL /*user_data*/);
        if (sst != ENS_OK) {
            fprintf(stderr, "  iter %d: espeak_ng_Synthesize status=%d\n", i, (int)sst);
        }

        int is_silent = (g_total_samples_iter < min_samples) ||
                        (g_max_abs_iter < silence_threshold);

        // Print every 10 iterations + always print silent ones.
        if (i % 10 == 0 || is_silent) {
            printf("  iter %3d: voice=%s text=%s  samples=%d  maxAbs=%d  %s\n",
                   i, voice_name, (i%2 ? "ru" : "en"),
                   g_total_samples_iter, g_max_abs_iter,
                   is_silent ? "*** SILENT ***" : "ok");
        }

        if (is_silent && silence_first_seen < 0) {
            silence_first_seen = i;
        }
    }

    printf("\n=== summary ===\n");
    if (silence_first_seen >= 0) {
        printf("VERDICT: silence reproduced inside libespeak-ng at iter %d\n",
               silence_first_seen);
        printf("         → bug is in libespeak-ng 1.52, NOT in the voicego plugin\n");
    } else {
        printf("VERDICT: libespeak-ng survived %d iterations without silence\n", N);
        printf("         → bug is in the voicego plugin's path (something Go/CGO does)\n");
    }

    espeak_ng_Terminate();
    return silence_first_seen >= 0 ? 1 : 0;
}
