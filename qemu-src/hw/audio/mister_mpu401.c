/*
 * MiSTer z486 / AO486 MPU-401 UART-Mode MIDI Interface (ports 0x330-0x331).
 *
 * Matches z486_MiSTer/src/system.sv (lines 2050-2123) register-for-register:
 *   - Write 0x331 (Command, e.g. 0xFF Reset / 0x3F UART): latches 0xFE ACK pending
 *   - Read  0x331 (Status): 0x00 if ACK pending (bit7=0 DSR, bit6=0 DRR), else 0x80
 *   - Read  0x330 (Data):   returns 0xFE and clears ACK pending
 *   - Write 0x330 (Data):   accepts MIDI TX byte cleanly without stalling
 */
#include "qemu/osdep.h"
#include "hw/isa/isa.h"
#include "hw/core/qdev-properties.h"
#include "qom/object.h"

extern void mister_sb16_set_mpu_irq(bool level);

#define TYPE_MISTER_MPU401 "mister-mpu401"
OBJECT_DECLARE_SIMPLE_TYPE(MisterMpu401State, MISTER_MPU401)

struct MisterMpu401State {
    ISADevice parent_obj;
    uint32_t iobase;
    bool ack_pending;
    bool uart_mode;
    uint64_t tx_bytes;
    PortioList port_list;
};

static uint32_t mpu401_read(void *opaque, uint32_t addr)
{
    MisterMpu401State *s = opaque;
    if (addr & 1) {
        /* Status port 0x331: bit7=0 data avail, bit6=0 ready for host write */
        return s->ack_pending ? 0x00 : 0x80;
    }
    /* Data port 0x330: ACK byte 0xFE */
    if (s->ack_pending) {
        s->ack_pending = false;
        mister_sb16_set_mpu_irq(false);
    }
    return 0xfe;
}

static void mpu401_write(void *opaque, uint32_t addr, uint32_t val)
{
    MisterMpu401State *s = opaque;
    if (addr & 1) {
        /* Command port 0x331: SB16 UART-only MPU-401 ignores non-0xFF commands while in UART mode */
        uint8_t cmd = (uint8_t)val;
        if (s->uart_mode && cmd != 0xff) {
            return;
        }
        if (cmd == 0xff) {
            s->uart_mode = false;
        } else if (cmd == 0x3f) {
            s->uart_mode = true;
        }
        s->ack_pending = true;
        mister_sb16_set_mpu_irq(true);
    } else {
        /* Data port 0x330: MIDI byte out */
        s->tx_bytes++;
    }
}

static const MemoryRegionPortio mpu401_portio_list[] = {
    { 0, 2, 1, .read = mpu401_read, .write = mpu401_write },
    PORTIO_END_OF_LIST(),
};

static void mpu401_realize(DeviceState *dev, Error **errp)
{
    MisterMpu401State *s = MISTER_MPU401(dev);
    s->ack_pending = false;
    s->uart_mode = false;
    s->tx_bytes = 0;
    portio_list_init(&s->port_list, OBJECT(s), mpu401_portio_list, s, "mister-mpu401");
    portio_list_add(&s->port_list, isa_address_space_io(&s->parent_obj), s->iobase);
}

static const Property mpu401_properties[] = {
    DEFINE_PROP_UINT32("iobase", MisterMpu401State, iobase, 0x330),
};

static void mpu401_reset(DeviceState *dev)
{
    MisterMpu401State *s = MISTER_MPU401(dev);
    s->ack_pending = false;
    s->uart_mode = false;
    mister_sb16_set_mpu_irq(false);
}

static void mpu401_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    dc->realize = mpu401_realize;
    device_class_set_legacy_reset(dc, mpu401_reset);
    set_bit(DEVICE_CATEGORY_SOUND, dc->categories);
    dc->desc = "MiSTer z486 MPU-401 UART MIDI Interface";
    device_class_set_props(dc, mpu401_properties);
}

static const TypeInfo mpu401_info = {
    .name          = TYPE_MISTER_MPU401,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof(MisterMpu401State),
    .class_init    = mpu401_class_init,
};

static void mpu401_register_types(void)
{
    type_register_static(&mpu401_info);
}

type_init(mpu401_register_types)
