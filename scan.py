import asyncio
from bleak import BleakScanner

async def main():
    print("Escaneando dispositivos Bluetooth (BLE) por 6 segundos...")
    devices = await BleakScanner.discover(timeout=6.0, return_adv=True)
    if not devices:
        print("No se encontraron dispositivos BLE. Verifica que el Bluetooth de la PC este encendido.")
        return

    print(f"\nSe encontraron {len(devices)} dispositivos:\n")
    # Sort by RSSI (strongest signal first)
    sorted_devs = sorted(devices.values(), key=lambda x: x[1].rssi if x[1].rssi is not None else -999, reverse=True)
    for dev, adv in sorted_devs:
        name = dev.name or adv.local_name or "(Sin nombre)"
        uuids = ", ".join(adv.service_uuids) if adv.service_uuids else ""
        print(f"  Nombre: {name:<25} | MAC: {dev.address} | RSSI: {adv.rssi} dBm | UUIDs: {uuids}")

if __name__ == "__main__":
    asyncio.run(main())
