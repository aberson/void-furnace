"""Operator launcher — Windows-side Streamlit app for double-click command spawn.

Lives outside the WSL-bound void_furnace_ui because it has to reach
``powershell.exe`` to open a real terminal window. Loads its command
catalog from ``operator-launcher/catalog.yaml`` at repo root.
"""
