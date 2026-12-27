"""Network topologies, and the ways to choose routes through them.

A topology is a NetworkX graph. Its nodes are hosts and switches, and its edges
are links. Each builder module has a `build` function:

- `fattree`: a three-layer fat tree
- `leaf_spine`: two layers of switches
- `rail`: a rail-optimized fabric for GPU servers
- `dragonfly`: fully meshed groups of routers, one link between each pair
- `torus`: a ring, grid or cube that wraps around

Every node has a `type`, either "host" or "switch", and a `layer` that says
where it sits. The links carry no rate or delay.

`routing` chooses paths through such a graph. `network` turns a graph into
running hosts, switches and links. `utils` makes random flows and writes
forwarding tables onto the nodes, for scripts that wire the devices themselves.
"""
