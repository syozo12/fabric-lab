import matplotlib.pyplot as plt
import matplotlib.patches as patches
from matplotlib.patches import FancyBboxPatch, Polygon

def draw_cylinder(ax, x, y, w, h, facecolor='#FFFFFF', edgecolor='#C9A86A', lw=1.3, zorder=3):
    """Draws a clean database cylinder centered horizontally at x+w/2."""
    ell_h = h * 0.22
    # Body rectangle
    body = patches.Rectangle((x, y + ell_h / 2), w, h - ell_h,
                             facecolor=facecolor, edgecolor='none', zorder=zorder)
    ax.add_patch(body)
    # Side borders
    ax.plot([x, x], [y + ell_h / 2, y + h - ell_h / 2], color=edgecolor, lw=lw, zorder=zorder + 1)
    ax.plot([x + w, x + w], [y + ell_h / 2, y + h - ell_h / 2], color=edgecolor, lw=lw, zorder=zorder + 1)
    # Bottom ellipse
    bottom = patches.Ellipse((x + w / 2, y + ell_h / 2), w, ell_h,
                             facecolor=facecolor, edgecolor=edgecolor, lw=lw, zorder=zorder)
    ax.add_patch(bottom)
    # Top ellipse
    top = patches.Ellipse((x + w / 2, y + h - ell_h / 2), w, ell_h,
                          facecolor='#FDFBF7', edgecolor=edgecolor, lw=lw, zorder=zorder + 2)
    ax.add_patch(top)

def draw_box(ax, x, y, w, h, text, facecolor='#FFFFFF', edgecolor='#555555',
             lw=1.1, fontsize=8.2, fontweight='normal', radius=0.08, zorder=3):
    """Draws a clean rounded box with centered text."""
    box = FancyBboxPatch((x, y), w, h,
                         boxstyle=f"round,pad=0,rounding_size={radius}",
                         facecolor=facecolor, edgecolor=edgecolor, lw=lw, zorder=zorder)
    ax.add_patch(box)
    ax.text(x + w / 2, y + h / 2, text, ha='center', va='center',
            fontsize=fontsize, fontweight=fontweight, color='#1A1A1A',
            linespacing=1.25, zorder=zorder + 1)

def draw_arrow_path(ax, pts, color='#4A4A4A', lw=1.2, ls='-', arrow=True, zorder=4):
    """Draws an orthogonal polyline with an optional arrowhead at the last point."""
    xs, ys = zip(*pts)
    if arrow and len(pts) >= 2:
        ax.plot(xs[:-1], ys[:-1], color=color, lw=lw, ls=ls, solid_capstyle='round', zorder=zorder)
        ax.annotate('', xy=pts[-1], xytext=pts[-2],
                    arrowprops=dict(arrowstyle='-|>,head_length=0.55,head_width=0.32',
                                    color=color, lw=lw, ls=ls, shrinkA=0, shrinkB=0),
                    zorder=zorder)
    else:
        ax.plot(xs, ys, color=color, lw=lw, ls=ls, zorder=zorder)

# --- Canvas Setup ---
fig, ax = plt.subplots(figsize=(14, 6.8), dpi=300)
ax.set_xlim(0, 14)
ax.set_ylim(0, 6.8)
ax.axis('off')
fig.patch.set_facecolor('white')

# --- 4 Main Domain Panels ---
domains = [
    # (x, y, w, h, facecolor, edgecolor, title)
    (0.35, 2.05, 2.45, 3.60, '#FCECF2', '#D49EB4', 'POLICE INGESTION DOMAIN\n(Org1MSP)'),
    (3.45, 2.05, 2.45, 3.60, '#E9F5F3', '#8CC0B9', 'OFF-CHAIN STORAGE &\nWEB DASHBOARD'),
    (6.75, 1.05, 3.35, 4.60, '#FDF1DF', '#D9B17E', 'FORENSIC LABORATORY DOMAIN\n(Org2MSP)'),
    (11.10, 1.05, 2.55, 4.60, '#E8F3F8', '#8EB8CE', 'HYPERLEDGER FABRIC CORE\n(evidence-channel v3.1.4)'),
]

for x, y, w, h, fc, ec, title in domains:
    rect = patches.Rectangle((x, y), w, h, facecolor=fc, edgecolor=ec, lw=1.6, zorder=1)
    ax.add_patch(rect)
    ax.text(x + w / 2, y + h - 0.36, title, ha='center', va='center',
            fontsize=9.0, fontweight='bold', color='#1C1C1C', linespacing=1.22, zorder=2)

# --- 1. Police Ingestion Domain (Org1MSP) ---
draw_box(ax, 0.72, 4.35, 1.72, 0.62, 'Raw CCTV Video\nStream', radius=0.05)
draw_box(ax, 0.72, 3.32, 1.72, 0.62, 'FFmpeg 10s\nSplitter Engine', radius=0.05)
draw_box(ax, 0.55, 2.22, 2.06, 0.72, '10-Second Segments ($S_1$..$S_n$)\n&\nSHA-256 Hashes', radius=0.05, fontsize=7.9)

draw_arrow_path(ax, [(1.58, 4.35), (1.58, 3.94)])
draw_arrow_path(ax, [(1.58, 3.32), (1.58, 2.94)])

# --- 2. Off-Chain Storage & Web Dashboard ---
draw_box(ax, 3.72, 4.10, 1.92, 0.85, 'Flask Web Dashboard\n(Role-Based Access:\nOrg1MSP & Org2MSP)', radius=0.05, fontsize=7.9)
draw_cylinder(ax, 3.85, 2.35, 1.66, 1.35, facecolor='#FFFFFF', edgecolor='#C9A86A', lw=1.3)
ax.text(4.68, 2.92, 'Off-Chain Evidence\nRepository\n(Encrypted Video\nSegments)', ha='center', va='center',
        fontsize=7.9, color='#1A1A1A', linespacing=1.22, zorder=6)

draw_arrow_path(ax, [(4.68, 4.10), (4.68, 3.70)])

# --- 3. Forensic Laboratory Domain (Org2MSP) ---
draw_box(ax, 7.50, 4.30, 1.85, 0.64, 'Independent Local\nSHA-256 Engine', radius=0.05)
draw_box(ax, 7.50, 3.35, 1.85, 0.64, 'Forensic Verification\nMatrix UI', radius=0.05)

# Diamond: Integrity Match Check
dx, dy, dw, dh = 8.42, 2.48, 0.90, 0.62
diamond = Polygon([(dx, dy + dh), (dx + dw, dy), (dx, dy - dh), (dx - dw, dy)],
                  closed=True, facecolor='#FFFFFF', edgecolor='#555555', lw=1.1, zorder=3)
ax.add_patch(diamond)
ax.text(dx, dy, "Integrity Match\nCheck\n($h_i$ == $h'_i$)?", ha='center', va='center',
        fontsize=7.9, color='#1A1A1A', linespacing=1.2, zorder=4)

# YES / NO Outcome Boxes
draw_box(ax, 6.90, 1.25, 1.48, 0.66, 'Seal VERIFIED\n(RecordCustodyEvent)', radius=0.05, fontsize=7.6)
draw_box(ax, 8.48, 1.25, 1.48, 0.66, 'Flag TAMPER\nDETECTED\n(RecordCustodyEvent;\nIsolate Segment $S_i$)', radius=0.05, fontsize=7.2)

draw_arrow_path(ax, [(8.42, 4.30), (8.42, 3.99)])
draw_arrow_path(ax, [(8.42, 3.35), (8.42, 3.10)])
# YES branch
draw_arrow_path(ax, [(7.52, 2.48), (7.52, 1.91)])
ax.text(7.52, 2.22, 'YES', ha='center', va='center', fontsize=7.6, fontweight='bold',
        color='#1A1A1A', bbox=dict(facecolor='#FDF1DF', edgecolor='none', pad=1.5), zorder=5)
# NO branch
draw_arrow_path(ax, [(9.32, 2.48), (9.32, 1.91)])
ax.text(9.32, 2.22, 'NO', ha='center', va='center', fontsize=7.6, fontweight='bold',
        color='#1A1A1A', bbox=dict(facecolor='#FDF1DF', edgecolor='none', pad=1.5), zorder=5)

# --- 4. Hyperledger Fabric Core ---
draw_box(ax, 11.42, 4.10, 1.92, 0.85, "Mutual Endorsement\nVerification\nAND('Org1MSP.peer',\n'Org2MSP.peer')", radius=0.05, fontsize=7.6)
draw_box(ax, 11.42, 2.82, 1.92, 0.85, 'etcd/Raft Ordering\nService\n(Port 7050,\nBatchTimeout = 2.0s)', radius=0.05, fontsize=7.6)
draw_cylinder(ax, 11.55, 1.20, 1.66, 1.32, facecolor='#FFFFFF', edgecolor='#5B8FA8', lw=1.3)
ax.text(12.38, 1.74, 'World State\n(LevelDB) &\nComposite Event\nSourced Log', ha='center', va='center',
        fontsize=7.6, color='#1A1A1A', linespacing=1.22, zorder=6)

draw_arrow_path(ax, [(12.38, 4.10), (12.38, 3.67)])
draw_arrow_path(ax, [(12.38, 2.82), (12.38, 2.52)])

# --- Cross-Domain Connectors ---

# 1. Police -> Off-Chain (Upload Segments)
draw_arrow_path(ax, [(2.61, 2.66), (3.12, 2.66), (3.12, 4.52), (3.72, 4.52)])
ax.text(3.12, 3.59, 'Upload\nSegments', ha='center', va='center', fontsize=7.8,
        color='#1A1A1A', bbox=dict(facecolor='white', edgecolor='none', pad=2), zorder=5)

# 2. Off-Chain -> Forensic Lab (Retrieve segments via API)
draw_arrow_path(ax, [(5.64, 4.62), (7.50, 4.62)])
ax.text(6.32, 4.62, 'Retrieve\nsegments\nvia API', ha='center', va='center', fontsize=7.8,
        color='#1A1A1A', bbox=dict(facecolor='white', edgecolor='none', pad=2), zorder=5)

# 3. Police -> Hyperledger Fabric (Tx Proposal: RegisterEvidence())
draw_arrow_path(ax, [(2.61, 2.48), (3.12, 2.48), (3.12, 0.72), (10.75, 0.72), (10.75, 4.52), (11.42, 4.52)])
ax.text(3.85, 1.75, 'Tx Proposal:\nRegisterEvidence()', ha='center', va='center', fontsize=7.8,
        color='#1A1A1A', bbox=dict(facecolor='white', edgecolor='none', pad=2), zorder=5)

# 4. Forensic Lab outcomes -> join bottom bus to Hyperledger Fabric
draw_arrow_path(ax, [(7.64, 1.25), (7.64, 0.72)], arrow=False)
draw_arrow_path(ax, [(9.22, 1.25), (9.22, 0.72)], arrow=False)
ax.text(10.55, 2.75, 'Write status\nto Ledger', ha='center', va='center', fontsize=7.8,
        color='#1A1A1A', bbox=dict(facecolor='white', edgecolor='none', pad=2), zorder=5)

# 5. Hyperledger World State -> Forensic Lab (Dashed read-only Query)
draw_arrow_path(ax, [(13.21, 1.74), (13.82, 1.74), (13.82, 5.95), (8.42, 5.95), (8.42, 5.65)],
                color='#4A4A4A', lw=1.2, ls='--', arrow=True)
ax.text(10.95, 6.08, 'Query: GetVerificationData()', ha='center', va='center',
        fontsize=8.2, fontweight='bold', color='#1A1A1A',
        bbox=dict(facecolor='white', edgecolor='none', pad=2), zorder=5)

# Save clean watermark-free files
plt.tight_layout(pad=0.3)
plt.savefig('fig1_architecture.png', dpi=300, bbox_inches='tight', facecolor='white')
plt.savefig('fig1_architecture.svg', bbox_inches='tight', facecolor='white')
print("Saved fig1_architecture.png and fig1_architecture.svg successfully!")
