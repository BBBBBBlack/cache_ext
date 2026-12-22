"""Exercise the actual compact ghost core against an independent FIFO model.

Checks membership/order/link integrity, collision chains, full-slot reuse and
serialized concurrent operations. This is not an in-kernel RCU/lockdep test.
"""
from pathlib import Path
import os
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[2]

class GhostG2Tests(unittest.TestCase):
    def test_core_model_and_boundaries(self):
        core = (ROOT/'linux/mm/cache_ext_ghost_fifo_core.h').read_text()
        preamble = '''#include <stdint.h>
#include <stdbool.h>
#include <assert.h>
#include <stdlib.h>
#include <string.h>
#include <pthread.h>
#include <stdio.h>
typedef uint32_t u32;
typedef uint64_t u64;
'''
        source = preamble + core.replace('#include <linux/types.h>', '') + r'''
_Static_assert(sizeof(struct ce_ghost_slot)==32, "slot size");
struct key { u64 a,b; };
static struct key key(unsigned id) {
    return (struct key){((u64)(id%7)<<40)|3, ((u64)(id/7)<<35)|9};
}
static bool eq(struct key a,struct key b) { return a.a==b.a && a.b==b.b; }
static struct ce_ghost_fifo q;
static struct key model[64];
static unsigned nr, nb;
static bool collide;
static pthread_mutex_t lock=PTHREAD_MUTEX_INITIALIZER;
static u32 bucket(struct key k) { return collide ? 0 : ((k.a>>40)^(k.b>>35))%nb; }
static void init(unsigned capacity,unsigned buckets,bool collision) {
    q=(struct ce_ghost_fifo){.capacity=capacity,.free_head=1};
    q.slots=calloc(capacity+1,sizeof(*q.slots));q.buckets=calloc(buckets,sizeof(u32));
    assert(q.slots && q.buckets);nr=0;nb=buckets;collide=collision;
    for(unsigned i=1;i<capacity;i++) q.slots[i].next=i+1;
}
static void verify(void) {
    bool fifo[65]={0}, hash[65]={0}, free_slots[65]={0};
    assert(q.count==nr && nr<=q.capacity);
    u32 prev=0;unsigned n=0;
    for(u32 i=q.head;i;i=q.slots[i].next) {
        assert(i<=q.capacity && !fifo[i] && n<nr);fifo[i]=true;
        assert(q.slots[i].prev==prev);
        assert(eq(model[n++],(struct key){q.slots[i].key0,q.slots[i].key1}));prev=i;
    }
    assert(n==nr && prev==q.tail);
    for(u32 b=0;b<nb;b++) {
        u32 link=CE_GHOST_HASH_HEAD|b;
        for(u32 i=q.buckets[b];i;i=q.slots[i].hash_next) {
            assert(i<=q.capacity && fifo[i] && !hash[i]);hash[i]=true;
            assert(q.slots[i].hash_prev==link);
            assert(bucket((struct key){q.slots[i].key0,q.slots[i].key1})==b);link=i;
        }
    }
    unsigned available=0;
    for(u32 i=q.free_head;i;i=q.slots[i].next) {
        assert(i<=q.capacity && !fifo[i] && !free_slots[i]);
        free_slots[i]=true;available++;
    }
    assert(available+nr==q.capacity);
    for(u32 i=1;i<=q.capacity;i++) assert(fifo[i]==hash[i] && (fifo[i]!=free_slots[i]));
}
static void op(bool consume,unsigned id) {
    struct key k=key(id);unsigned at=0;
    while(at<nr && !eq(model[at],k)) at++;
    bool exists=at<nr;
    if(consume) {
        assert(ce_ghost_consume(&q,bucket(k),k.a,k.b)==exists);
        if(exists) { memmove(model+at,model+at+1,(nr-at-1)*sizeof(*model));nr--; }
    } else {
        assert(ce_ghost_record(&q,bucket(k),k.a,k.b)==!exists);
        if(exists) { memmove(model+at,model+at+1,(nr-at-1)*sizeof(*model));nr--; }
        if(nr==q.capacity) { memmove(model,model+1,(nr-1)*sizeof(*model));nr--; }
        model[nr++]=k;
    }
    verify();
}
static void done(void) { free(q.slots);free(q.buckets); }
static u32 random32(u32 *x) { *x^=*x<<13;*x^=*x>>17;*x^=*x<<5;return *x; }
static void *worker(void *arg) {
    u32 seed=(uintptr_t)arg+71;
    for(unsigned i=0;i<10000;i++) {
        u32 v=random32(&seed);
        pthread_mutex_lock(&lock);op(v%3==0,(v>>8)%151);pthread_mutex_unlock(&lock);
    }
    return NULL;
}
static void maximum_indices(void) {
    /* Sparse virtual allocation: touch only the extreme indices, no huge walk. */
    const u32 cap=1U<<22,b=cap-1;
    struct ce_ghost_fifo big={.capacity=cap,.free_head=cap};
    big.slots=calloc((size_t)cap+1,sizeof(*big.slots));big.buckets=calloc(cap,sizeof(u32));
    assert(big.slots && big.buckets);
    assert(ce_ghost_record(&big,b,1,2)==1);
    assert(big.buckets[b]==cap && big.slots[cap].hash_prev==(CE_GHOST_HASH_HEAD|b));
    big.free_head=1;
    assert(ce_ghost_record(&big,b,3,4)==1);
    assert(big.slots[cap].hash_prev==1);
    assert(ce_ghost_consume(&big,b,3,4));
    assert(big.slots[cap].hash_prev==(CE_GHOST_HASH_HEAD|b));
    assert(ce_ghost_consume(&big,b,1,2));
    assert(!big.count && !big.buckets[b] && !big.head && !big.tail);
    free(big.slots);free(big.buckets);
}
int main(void) {
    init(3,4,true);
    op(false,1);op(false,2);op(false,3);
    op(true,2); /* middle of hash and FIFO */
    op(false,4);op(true,4); /* hash head, successor inherits bucket zero */
    op(true,1);op(true,3);op(true,3); /* tail, singleton, absent */
    op(false,1);op(false,2);op(false,3);
    op(false,2);op(false,2); /* duplicate refresh, then already tail */
    op(false,4);op(false,5); /* full reuse under collisions */
    done();
    unsigned capacities[]={1,3,17,64};
    for(unsigned c=0;c<4;c++) for(unsigned collision=0;collision<2;collision++) {
        init(capacities[c],16,collision);u32 seed=42+c;
        for(unsigned i=0;i<50000;i++) {u32 v=random32(&seed);op(v%3==0,(v>>8)%151);}
        done();
    }
    init(64,16,false);pthread_t threads[8];
    for(uintptr_t i=0;i<8;i++) assert(!pthread_create(&threads[i],NULL,worker,(void*)i));
    for(unsigned i=0;i<8;i++) assert(!pthread_join(threads[i],NULL));
    verify();done();maximum_indices();
    puts("PASS 32B; targeted cases; 400000 model operations; 80000 threaded operations; 2^22 boundaries");
}
'''
        with tempfile.TemporaryDirectory(prefix='ghost-g2-') as tmp:
            src=Path(tmp)/'test.c';binary=Path(tmp)/'test';src.write_text(source)
            subprocess.run(['cc','-std=gnu11','-O1','-g','-Wall','-Wextra','-Werror',
                            '-fsanitize=address,undefined','-pthread',str(src),'-o',str(binary)],check=True)
            env=os.environ.copy();env['ASAN_OPTIONS']='detect_leaks=0'
            subprocess.run([str(binary)],check=True,env=env)

if __name__=='__main__':unittest.main()
