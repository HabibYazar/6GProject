from nsg_ai.kpm_health import clean_samples, caveats_for

samples = [4294966948, 100, 200]
kept, dropped = clean_samples("DRB.BufferSize.Qos", samples)
print("Kept:", kept, "Dropped:", dropped)
print("Caveats:", caveats_for(["DRB.BufferSize.Qos"]))
