import importlib.util
from pathlib import Path
import unittest
import subprocess
import tempfile

spec = importlib.util.spec_from_file_location('holder', Path(__file__).parents[1]/'analyze_filemap_holder.py')
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)


class HolderIntervals(unittest.TestCase):
    def test_actual_phase_emit_without_locking_output(self):
        """Exercise the actual BPF helpers at the v1 recursion-triggering transition."""
        root = Path(__file__).parents[1]
        source = (root/'filemap_holder.bpf.c').read_text()
        self.assertNotIn('BPF_MAP_TYPE_RINGBUF', source)
        self.assertNotIn('nested_begin', source)
        self.assertNotIn('bpf_ringbuf_', source)
        def function(name):
            start = source.index('static __always_inline void '+name+'(')
            body = source.index('{', start); depth = 1; end = body+1
            while depth:
                depth += (source[end] == '{') - (source[end] == '}'); end += 1
            return source[start:end]
        program = '''
#include <assert.h>
#include <string.h>
#include <stdint.h>
#include "filemap_holder.h"
typedef uint64_t __u64;
typedef uint32_t __u32;
static struct holder_state st;
static struct holder_counts ct;
static struct holder_event rows[HOLDER_CAPACITY];
static int events, enabled = 1;
static __u64 next_event, target_lock = 123, tick = 10;
static struct holder_state *state(void) { return &st; }
static struct holder_counts *count(void) { return &ct; }
static __u64 bpf_get_current_pid_tgid(void) { return 1; }
static __u64 bpf_ktime_get_ns(void) { return ++tick; }
static void *bpf_map_lookup_elem(void *map, __u32 *key) {
    assert(map == &events); assert(*key < HOLDER_CAPACITY); return &rows[*key];
}
'''+function('emit')+'\n'+function('phase_begin')+'\n'+function('phase_end')+'''
int main(void) {
    st.hold.start = 1; st.hold.pid_tgid = 1;
    phase_begin(DELETE_NODE); phase_begin(REGISTRY_ACQUIRE);
    phase_end(REGISTRY_ACQUIRE); /* v1 emitted while DELETE_NODE remained active */
    assert(st.phase[DELETE_NODE] && !st.phase[REGISTRY_ACQUIRE]);
    phase_begin(REGISTRY_BODY); phase_end(REGISTRY_BODY); phase_end(DELETE_NODE);
    phase_begin(GHOST); phase_end(GHOST);
    assert(next_event == 4 && ct.phases == 4 && !ct.event_drops);
    assert(rows[0].phase == REGISTRY_ACQUIRE && rows[1].phase == REGISTRY_BODY);
    for (int i=0; i<4; i++) assert(rows[i].start < rows[i].end && rows[i].parent == 1);
    next_event = HOLDER_CAPACITY; emit(&rows[0], &ct);
    assert(ct.event_drops == 1 && next_event == HOLDER_CAPACITY+1);
}
'''
        with tempfile.TemporaryDirectory() as tmp:
            c = Path(tmp)/'regression.c'; binary = Path(tmp)/'regression'; c.write_text(program)
            subprocess.run(['cc', '-O2', '-Wall', '-Werror', '-I'+str(root), str(c), '-o', str(binary)], check=True)
            subprocess.run([str(binary)], check=True)

    def fixture(self):
        def e(a, b, t, pid=1, parent=0, phase=0):
            return dict(start=a, end=b, type=t, pid=pid, parent=parent, phase=phase,
                        lock=123, cpu=0, stack=0, comm=b'holder')
        events = [e(10, 90, 1), e(0, 100, 2, pid=2), e(20, 80, 3, parent=10, phase=2),
                  e(30, 50, 3, parent=10, phase=3)]
        counts = dict(event_drops=0, stack_errors=0, collisions=0, phase_errors=0,
                      pending_holds=0, pending_waits=0, target_lock=123, event_size=m.EVENT.size,
                      acquired=1, released=1, waits=1, wait_ends=1, phases=2)
        return events, counts

    def run_analysis(self, events, counts):
        return m.analyze(events, counts, {'0': ['100']}, '0000000000000100 T __remove_mapping\n')

    def test_overlap_and_nested_exclusive(self):
        report = self.run_analysis(*self.fixture())
        self.assertEqual(report['matched_wait_pct'], 80)
        self.assertEqual(report['overlap_ns_by_phase_exclusive'],
                         {'outside_measured_phases': 20, 'valid_del_other': 40, 'registry_acquire_helper': 20})
        self.assertEqual(sum(report['overlap_ns_by_phase_exclusive'].values()), report['matched_overlap_ns'])

    def test_loss_rejected(self):
        events, counts = self.fixture(); counts['event_drops'] = 1
        with self.assertRaises(ValueError): self.run_analysis(events, counts)

    def test_invalid_parent_rejected(self):
        events, counts = self.fixture(); events[2]['end'] = 101
        with self.assertRaises(ValueError): self.run_analysis(events, counts)

    def test_self_wait_rejected(self):
        events, counts = self.fixture(); events[1]['pid'] = 1
        with self.assertRaises(ValueError): self.run_analysis(events, counts)


if __name__ == '__main__': unittest.main()
