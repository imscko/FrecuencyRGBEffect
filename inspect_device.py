import asyncio
from bleak import BleakClient

MAC = "BE:68:6A:00:4E:EA"

async def main():
    print(f"Conectando a BJ_LED ({MAC})...")
    async with BleakClient(MAC) as client:
        print(f"Conectado: {client.is_connected}\n")
        for service in client.services:
            print(f"[Servicio] {service.uuid} ({service.description})")
            for char in service.characteristics:
                props = ", ".join(char.properties)
                print(f"   └── [Caracteristica] {char.uuid} | Props: [{props}]")

if __name__ == "__main__":
    asyncio.run(main())
