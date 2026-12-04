/* CPU burner with recognizable function names for the end-to-end test.
 * gcc -O1 -g -fno-omit-frame-pointer -fno-inline -o hot hot.c ; ./hot <seconds> */
#include <stdlib.h>
#include <time.h>

volatile unsigned long sink;

__attribute__((noinline)) void hot_spin_loop(void) {
    for (unsigned long i = 0; i < 40000000UL; i++) sink += i * i;
}

__attribute__((noinline)) void warm_helper(void) {
    for (unsigned long i = 0; i < 4000000UL; i++) sink ^= i;
}

__attribute__((noinline)) void handle_request(void) {
    hot_spin_loop();
    warm_helper();
}

int main(int argc, char **argv) {
    int secs = argc > 1 ? atoi(argv[1]) : 30;
    time_t end = time(NULL) + secs;
    while (time(NULL) < end) handle_request();
    return 0;
}
