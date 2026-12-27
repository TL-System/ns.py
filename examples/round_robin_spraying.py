"""Round-robin spraying gives each packet of a flow the next path in turn.

              +--- spine 0 ---+
              +--- spine 1 ---+
    leaf 4 ---+               +--- leaf 5        host 6 is on leaf 4, host 7 on leaf 5
              +--- spine 2 ---+
              +--- spine 3 ---+

`routing.spray` answers one question: which path does packet number n of a flow
take? It keeps no state, so the sender counts the packets. In round-robin mode, a
hash of the flow picks where to start, and packet n goes n paths further,
wrapping around. So a flow's load is even to within one packet. But every flow
keeps its starting point for good: two flows that start on the same spine and
send in step meet there again with every packet. "permute" also uses each spine
once per four packets, but draws a new start and direction for each round.

Ten packets on four paths make two full rounds and two more packets, so
round-robin puts 3 on two spines and 2 on the others. Below, "shared" counts the
packet numbers, out of 1000, at which flows 4 and 5 pick the same spine. The same
spine every time is 1000. An independent pick would give about a quarter.

Output:
    Spine of packets 0 to 9:
      round_robin  flow 4: 1 2 3 0 1 2 3 0 1 2
      round_robin  flow 5: 1 2 3 0 1 2 3 0 1 2
      permute      flow 4: 1 2 3 0 0 3 2 1 2 1
      permute      flow 5: 1 0 3 2 2 3 0 1 3 0

    Packets 0 to 999:
      round_robin  flow 4 on spines 0 to 3: [250, 250, 250, 250], shared: 1000
      permute      flow 4 on spines 0 to 3: [250, 250, 250, 250], shared: 230

    uv run python examples/round_robin_spraying.py
"""

from ns.topos import leaf_spine
from ns.topos.routing import all_shortest_paths, spray


def spines(paths: list[list[int]], flow_id: int, mode: str, count: int) -> list[int]:
    """The spine that each of the first `count` packets of a flow crosses."""
    # A path is host, leaf, spine, leaf, host, so the spine is the third node.
    return [spray(paths, flow_id, n, mode)[2] for n in range(count)]


def main() -> None:
    # Two leaves, four spines and one host per leaf: four equal paths.
    graph = leaf_spine.build(leaves=2, spines=4)
    paths = all_shortest_paths(graph, 6, 7)

    # Flows 4 and 5 happen to start on the same spine in round-robin mode.
    print("Spine of packets 0 to 9:")
    for mode in ("round_robin", "permute"):
        for flow_id in (4, 5):
            print(f"  {mode:<12} flow {flow_id}:", *spines(paths, flow_id, mode, 10))

    print("\nPackets 0 to 999:")
    for mode in ("round_robin", "permute"):
        first = spines(paths, 4, mode, 1000)
        second = spines(paths, 5, mode, 1000)

        load = [first.count(spine) for spine in range(4)]
        shared = sum(a == b for a, b in zip(first, second))
        print(f"  {mode:<12} flow 4 on spines 0 to 3: {load}, shared: {shared}")


if __name__ == "__main__":
    main()
