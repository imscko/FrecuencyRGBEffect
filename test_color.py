import asyncio
from bleak import BleakClient

MAC = "BE:68:6A:00:4E:EA"
CHAR_UUID = "0000ee01-0000-1000-8000-00805f9b34fb"

async def main():
    print(f"Conectando a BJ_LED ({MAC})...")
    async with BleakClient(MAC) as client:
        print("Conectado! Enviando prueba de colores (Rojo -> Verde -> Azul)...")
        # Encender (por si acaso)
        await client.write_gatt_char(CHAR_UUID, bytes([0x69, 0x96, 0x02, 0x01, 0x01]), response=False)
        await asyncio.sleep(0.3)

        colors = [
            ("Rojo",  (255, 0, 0)),
            ("Verde", (0, 255, 0)),
            ("Azul",  (0, 0, 255)),
        ]
        for name, (r, g, b) in colors:
            print(f" -> {name} ({r}, {g}, {b})")
            pkt = bytes([0x69, 0x96, 0x05, 0x02, r, g, b, 0x7F])
            await client.write_gatt_char(CHAR_UUID, pkt, response=False)
            await asyncio.sleep(1.5)

        print("Prueba terminada!")

if __name__ == "__main__":
    asyncio.run(main())
