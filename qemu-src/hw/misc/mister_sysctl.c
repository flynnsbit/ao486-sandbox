/*
 * MiSTer z486 / AO486 SYSCTL ISA interface (ports 0x8888..0x888F).
 *
 * Matches z486_MiSTer/src/soc/sysctl.sv register-for-register:
 *   - 0x8888 (R/W): control (committed on write of 0xA1 to 0x8889, i.e. OUTW 0x8888, 0xA1xx)
 *   - 0x8889 (R/W): reads 0xA1; writing 0xA1 commits pending_control -> control
 *   - 0x888A..0x888D (R): "Z486"
 *   - 0x888E (R): 0x01 (capability ABI revision)
 *   - 0x888F (R): 0xFF (all 8 speed selectors supported)
 */
#include "qemu/osdep.h"
#include "hw/isa/isa.h"
#include "hw/core/qdev-properties.h"
#include "migration/vmstate.h"
#include "qom/object.h"

#define TYPE_MISTER_SYSCTL "mister-sysctl"
OBJECT_DECLARE_SIMPLE_TYPE(MisterSysctlState, MISTER_SYSCTL)

struct MisterSysctlState {
    ISADevice parent_obj;
    MemoryRegion io;
    uint32_t iobase;
    uint8_t control;
    uint8_t pending_control;
};

static uint64_t mister_sysctl_read(void *opaque, hwaddr addr, unsigned size)
{
    MisterSysctlState *s = opaque;
    if (size == 2) {
        return mister_sysctl_read(opaque, addr, 1) |
               (mister_sysctl_read(opaque, addr + 1, 1) << 8);
    }
    switch (addr & 7) {
    case 0: return s->control;
    case 1: return 0xA1;
    case 2: return 'Z';
    case 3: return '4';
    case 4: return '8';
    case 5: return '6';
    case 6: return 0x01;
    default: return 0xFF;
    }
}

static void mister_sysctl_write(void *opaque, hwaddr addr, uint64_t val, unsigned size)
{
    MisterSysctlState *s = opaque;
    if (size == 2) {
        mister_sysctl_write(opaque, addr, val & 0xFF, 1);
        mister_sysctl_write(opaque, addr + 1, (val >> 8) & 0xFF, 1);
        return;
    }
    uint8_t b = (uint8_t)val;
    if ((addr & 7) == 0) {
        s->pending_control = b;
    } else if ((addr & 7) == 1 && b == 0xA1) {
        s->control = s->pending_control;
    }
}

static const MemoryRegionOps mister_sysctl_ops = {
    .read = mister_sysctl_read,
    .write = mister_sysctl_write,
    .valid.min_access_size = 1,
    .valid.max_access_size = 2,
    .endianness = DEVICE_LITTLE_ENDIAN,
};

static void mister_sysctl_reset(DeviceState *dev)
{
    MisterSysctlState *s = MISTER_SYSCTL(dev);
    s->control = 0;
    s->pending_control = 0;
}

static void mister_sysctl_realize(DeviceState *dev, Error **errp)
{
    MisterSysctlState *s = MISTER_SYSCTL(dev);
    ISADevice *isadev = ISA_DEVICE(dev);
    s->control = 0;
    s->pending_control = 0;
    memory_region_init_io(&s->io, OBJECT(s), &mister_sysctl_ops, s, "mister-sysctl", 8);
    isa_register_ioport(isadev, &s->io, s->iobase);
}

static const VMStateDescription vmstate_mister_sysctl = {
    .name = "mister-sysctl",
    .version_id = 1,
    .minimum_version_id = 1,
    .fields = (const VMStateField[]) {
        VMSTATE_UINT8(control, MisterSysctlState),
        VMSTATE_UINT8(pending_control, MisterSysctlState),
        VMSTATE_END_OF_LIST()
    }
};

static const Property mister_sysctl_props[] = {
    DEFINE_PROP_UINT32("iobase", MisterSysctlState, iobase, 0x8888),
};

static void mister_sysctl_class_init(ObjectClass *klass, const void *data)
{
    DeviceClass *dc = DEVICE_CLASS(klass);
    dc->realize = mister_sysctl_realize;
    dc->vmsd = &vmstate_mister_sysctl;
    device_class_set_legacy_reset(dc, mister_sysctl_reset);
    dc->desc = "MiSTer z486/AO486 SYSCTL Platform Control (0x8888-0x888F)";
    device_class_set_props(dc, mister_sysctl_props);
}

static const TypeInfo mister_sysctl_info = {
    .name          = TYPE_MISTER_SYSCTL,
    .parent        = TYPE_ISA_DEVICE,
    .instance_size = sizeof(MisterSysctlState),
    .class_init    = mister_sysctl_class_init,
};

static void mister_sysctl_register_types(void)
{
    type_register_static(&mister_sysctl_info);
}

type_init(mister_sysctl_register_types)
