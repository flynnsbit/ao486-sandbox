/*
 * MiSTer z486 / AO486 IBM PC Gameport Joystick (ISA port 0x201)
 *
 * Matches z486_MiSTer/src/soc/joystick.v (standard timed IBM PC gameport):
 *   - Write any byte to 0x201 triggers the 4 RC one-shot axis timers.
 *   - IBM Joystick Time formula: t = 24.2 us + 0.011 * r us = 1.1 us * (22 + 1000 * pos / 255)
 *     Center (pos=128) => ~576 us (~576,000 ns) virtual-clock discharge time.
 *   - Read 0x201 returns:
 *       bits [7:4] = active-low buttons (1 = not pressed, 0 = pressed)
 *       bits [3:0] = active-high axis RC discharge state (1 while charging, 0 when expired)
 */
#include "qemu/osdep.h"
#include "hw/isa/isa.h"
#include "hw/core/qdev-properties.h"
#include "migration/vmstate.h"
#include "qemu/timer.h"
#include "qom/object.h"

extern int64_t mister_isa_pace_io(void);

#define TYPE_MISTER_JOYSTICK "mister-joystick"
OBJECT_DECLARE_SIMPLE_TYPE(MisterJoystickState, MISTER_JOYSTICK)

struct MisterJoystickState {
    ISADevice parent_obj;
    MemoryRegion io;
    uint32_t iobase;
    uint8_t disabled_mask; /* bit0=disable Joy1 (axes 0-1), bit1=disable Joy2 (axes 2-3) */
    uint8_t axis_pos[4];   /* [0..255], default 128 = center */
    uint8_t buttons;       /* bitmask: 1 = pressed (inverted to active-low on read) */
    int64_t expire_ns[4];  /* virtual-clock expiry timestamp per axis */
};

static int64_t axis_duration_ns(uint8_t pos)
{
    /* Exact match to z486_MiSTer/src/soc/joystick.v:183 (1.1 us ticks * count) */
    int64_t count = 22 + ((int64_t)pos * 1000) / 255;
    return count * 1100;
}

static uint64_t mister_joystick_read(void *opaque, hwaddr addr, unsigned size)
{
    MisterJoystickState *s = opaque;
    /* 8 MHz ISA bus pacing (12 BCLKs = 1.5 us per 0x201 access, matching
     * z486_MiSTer/src/iobus_adapter.sv: prevents ~10x polling overflow in Timed mode). */
    int64_t isa_shortfall = mister_isa_pace_io();
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    if (isa_shortfall > 0) {
        for (int i = 0; i < 4; i++) {
            if (s->expire_ns[i] > now) {
                s->expire_ns[i] -= isa_shortfall;
            }
        }
    }
    uint8_t val = (uint8_t)((~s->buttons & 0x0F) << 4);
    for (int i = 0; i < 4; i++) {
        bool axis_dis = (i < 2) ? ((s->disabled_mask & 1) != 0) : ((s->disabled_mask & 2) != 0);
        if (axis_dis || now < s->expire_ns[i]) {
            val |= (1U << i);
        }
    }
    return val;
}

static void mister_joystick_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    MisterJoystickState *s = opaque;
    (void)mister_isa_pace_io();
    int64_t now = qemu_clock_get_ns(QEMU_CLOCK_VIRTUAL);
    for (int i = 0; i < 4; i++) {
        s->expire_ns[i] = now + axis_duration_ns(s->axis_pos[i]);
    }
}

static const MemoryRegionOps mister_joystick_ops = {
    .read = mister_joystick_read,
    .write = mister_joystick_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 1,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static void mister_joystick_realize(DeviceState *dev, Error **errp)
{
    MisterJoystickState *s = MISTER_JOYSTICK(dev);
    ISADevice *isadev = ISA_DEVICE(dev);

    for (int i = 0; i < 4; i++) {
        s->axis_pos[i] = 128;
        s->expire_ns[i] = 0;
    }
    s->buttons = 0;

    memory_region_init_io(&s->io, OBJECT(s), &mister_joystick_ops, s, "mister-joystick", 1);
    isa_register_ioport(isadev, &s->io, s->iobase);
}

static const VMStateDescription vmstate_mister_joystick = {
    .name = "mister-joystick",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT8_ARRAY(axis_pos, MisterJoystickState, 4),
        VMSTATE_UINT8(buttons, MisterJoystickState),
        VMSTATE_INT64_ARRAY(expire_ns, MisterJoystickState, 4),
        VMSTATE_END_OF_LIST()
    }
};

static const Property mister_joystick_props[] = {
    DEFINE_PROP_UINT32("iobase", MisterJoystickState, iobase, 0x201),
    DEFINE_PROP_UINT8("disabled-mask", MisterJoystickState, disabled_mask, 0x00),
};

static void mister_joystick_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    dc->realize = mister_joystick_realize;
    dc->vmsd = &vmstate_mister_joystick;
    dc->desc = "MiSTer z486/AO486 IBM PC Gameport Joystick (0x201)";
    device_class_set_props(dc, mister_joystick_props);
}

static const TypeInfo mister_joystick_info = {
    .name          = TYPE_MISTER_JOYSTICK,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof(MisterJoystickState),
    .class_init    = mister_joystick_class_init,
};

static void mister_joystick_register_types(void)
{
    type_register_static(&mister_joystick_info);
}

type_init(mister_joystick_register_types)
