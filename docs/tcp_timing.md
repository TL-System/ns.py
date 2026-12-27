# TCP Timing Contract

`TCPPacketGenerator` sends a byte stream through `put()`/`out` connections.
Each `TCPSink` represents one connection whose first data byte has sequence
zero. This transport model omits connection handshakes,
TCP timestamps, SACK, receive-window limits, and delayed ACKs.

Sequences, data sizes, congestion windows, and in-flight counts are bytes. TCP
segments contain whole bytes and follow the controller's positive integer `mss`
(512 if omitted). A finite flow's final segment contains exactly the remaining
bytes. An application write is sent at once if the window allows it, even when it
is shorter than a segment. If a segment does not fit into the remaining window,
CUBIC waits until it does, while Reno and DCTCP send the part that fits.
Generic packet/link sizes can still be floats; TCP's byte-stream rules are stricter.

## Receiver and delivery accounting

`TCPSink.recv_buffer` stores sorted, merged half-open byte intervals `[start,end)`.
Adjacent ranges merge, overlaps contribute no second copy, and a gap prevents
the cumulative ACK frontier `next_seq_expected` (`RCV.NXT`) from advancing.
The merged `[0, RCV.NXT)` prefix remains in the buffer to absorb late duplicates;
this is a received-range ledger rather than application payload storage.

`TCPSink.bytes_delivered` is a read-only view of `RCV.NXT`: the number of unique
contiguous application bytes. Buffered data beyond a gap waits for the gap to
close. Inherited `packets_received`, `bytes_received`, `arrivals`, and `waits`
describe **physical arrivals**, including repeated data after loss of an ACK.
For example, receiving a 123-byte segment twice counts 246 physical bytes but
delivers 123 application bytes. Delivery counting is independent of optional
arrival/wait sample recording.

Every physical data arrival generates an immediate 40-byte cumulative ACK,
including duplicate and out-of-order data. Hosted ACKs keep the data flow ID.
Standalone ACKs add 10000. With a [host](exact.md#tcp-flows) at each endpoint,
ACKs also share the host's transmit queue with data. `Packet.packet_id` remains
the byte offset, and the host assigns a distinct `uid` to every attempt and ACK.
Senders accept their own ACKs within the transmitted byte range; stale,
unrelated, noninteger, and future ACKs cannot release credit. The receiver
echoes each attempt's `sent_time` without owning RTT/RTO estimation.

## Sender state and packet ownership

Each sender keeps logical outstanding segment state keyed by the segment's
starting byte sequence. Every new send or retransmission emits a fresh `Packet`.
Queued physical attempts remain unchanged when an ACK retires or trims logical
state. A partial ACK leaves just the unacknowledged suffix available for recovery.
In-flight bytes count unique sent bytes beyond `SND.UNA`, so retransmitting does
not add a second copy to flight size.

`Packet.time` is the **original first-transmit timestamp** on every attempt of
the same logical range. Sink waits therefore include recovery delay. The sender
records the latest attempt time separately; ACKs may echo `Packet.time` for
compatibility, but the sender never uses that echo as an RTT measurement.
Send transitions register byte state and arm the timer before forwarding data:
a direct synchronous `TCPSink.put()` can safely ACK the new send inline.

## Recovery and RTT/RTO

Each connection has one retransmission timer for its oldest outstanding range.
Sending later new segments does not move that deadline. An advancing cumulative
ACK restarts it from the current time for the remaining oldest range; a completed
flow stops it. Timeout retransmits only that oldest range and doubles the RTO.
Three duplicate ACKs enter fast recovery and retransmit the first hole. The
third one also restarts the timer. It does nothing while an earlier loss is still
being repaired. During fast recovery, a partial ACK or an extra duplicate ACK may
release one fresh segment. A partial
recovery ACK retransmits the next hole while retaining the recovery frontier;
the connection exits recovery when the ACK covers the bytes outstanding at entry.
After a timeout, each advancing ACK below the recovery point also retries the
next hole. The guarded send loop finishes the current put before retrying and
checks that the requested range is still missing.

TCP samples the echoed attempt time in `sent_time`, with a one-nanosecond floor.
`TCPSink` always sets
this echo. For an ACK without it, such as a hand-built one, Karn's rule applies.
Only an ACK for one complete, never-retransmitted, never-partially-ACKed
outstanding segment then supplies an RTT sample. An ACK spanning multiple
segments is ambiguous. Ambiguous ACKs retain the current backed-off RTO. With
zero delay between sender and receiver, a sample is the one-nanosecond floor.

The estimator follows RFC 6298: the first sample initializes SRTT to RTT and
RTTVAR to RTT/2; later samples update RTTVAR using the previous SRTT before
updating SRTT. RTO is `SRTT + max(G, 4*RTTVAR)`, clamped to 1–60 seconds. TCP
starts at 1 second and uses `G=0.001` seconds. Backoff also caps at 60 seconds.
The granularity limits the estimator's uncertainty term, not SimPy's clock.

Each RFC 6298 average is floored to whole nanoseconds, for Reno, CUBIC and DCTCP
alike. TCP's attempt sampling and integer averages follow Days `fa99eb32`.

## Application deadlines and equal-time events

`Flow.start_time` and `finish_time` are absolute simulation seconds. An omitted
finish time is unbounded. `finish_time` is exclusive for **new transmitted data**:
an application arrival or ACK at that timestamp cannot emit new
bytes. Already transmitted bytes still retransmit and drain after the deadline.
The finite application volume caps bytes written and emitted; reaching the
new-data deadline may leave an unsent application suffix.

TCP sends directly on a start, an application write or an ACK, whenever its
application bytes and window permit. A future application write has one wakeup,
and a due write needs none. The plain SimPy event `sender.action` signals the last
new send or the deadline.
Retransmissions are recovery actions and may occur after the new-data deadline.

An ACK that arrives at the retransmission deadline cancels the timeout
regardless of which event was scheduled first.
Numeric `env.run(until=t)` also excludes ordinary events at `t`. Tests observe
past the boundary and drain past backed-off deadlines rather than mistaking an
exclusive observation cutoff for missing transport work.
