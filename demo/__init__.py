"""Demo traffic: a stand-in for the collector, so the read-path views show a living fabric without switches.

`python -m demo.setup` makes the example fabric's switches active with documentation addresses and
gives it segments; `python -m demo` (compose override `deploy/compose.demo.yaml`, in place of the
collector) then makes up what real switches would report. Nothing here talks to a network device.
"""
