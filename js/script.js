// Canvas Animation
const canvas = document.getElementById('deepSeaCanvas');
const ctx = canvas.getContext('2d');
const depthOverlay = document.getElementById('depth-pressure');
let width, height, particles = [];
let scrollY = window.scrollY, lastScrollY = window.scrollY, targetV = 0, currentV = 0;

window.addEventListener('scroll', () => {
    scrollY = window.scrollY;
    targetV = (scrollY - lastScrollY) * 0.4;
    lastScrollY = scrollY;
    const depth = Math.min(scrollY / (document.body.scrollHeight - height || 1), 1);
    if (depthOverlay) depthOverlay.style.opacity = depth * 0.9;
});

// ----------------------------------------------------
// ROBUST CUSTOM CURSOR
// ----------------------------------------------------
const cursor = document.getElementById('custom-cursor');
let lastTouchTime = 0;
let isCursorActive = false;

window.addEventListener('touchstart', () => {
    lastTouchTime = Date.now();
    if (isCursorActive && cursor) {
        document.body.classList.remove('custom-cursor-active');
        cursor.style.opacity = '0';
        isCursorActive = false;
    }
}, { passive: true });

window.addEventListener('mousemove', (e) => {
    if (!cursor || Date.now() - lastTouchTime < 500) return;
    if (!isCursorActive) {
        document.body.classList.add('custom-cursor-active');
        cursor.style.opacity = '1';
        isCursorActive = true;
    }
    cursor.style.left = `${e.clientX}px`;
    cursor.style.top = `${e.clientY}px`;
});

document.addEventListener('mouseover', (e) => {
    if (e.target.closest('a, button, input, select, textarea, .interactive-element, .map-trigger, .group')) {
        document.body.classList.add('cursor-hover');
    } else {
        document.body.classList.remove('cursor-hover');
    }
});

function resize() {
    width = canvas.width = window.innerWidth;
    height = canvas.height = window.innerHeight;
    particles = [];
    const count = Math.floor((width * height) / 12000);
    for (let i = 0; i < count; i++) {
        particles.push({
            x: Math.random() * width,
            y: Math.random() * height,
            s: Math.random() * 2.5 + 0.5,
            op: Math.random() * 0.5 + 0.1,
            df: (Math.random() * 2.5 + 0.5) / 3
        });
    }
}
window.addEventListener('resize', resize);
resize();

function animate() {
    ctx.clearRect(0, 0, width, height);
    currentV += (targetV - currentV) * 0.1;
    targetV *= 0.9;

    particles.forEach((p) => {
        p.y -= 0.2 + (currentV * p.df);
        if (p.y < -20) {
            p.y = height + 20;
            p.x = Math.random() * width;
        } else if (p.y > height + 20) {
            p.y = -20;
        }
        ctx.beginPath();
        ctx.arc(p.x, p.y, p.s, 0, Math.PI * 2);
        ctx.fillStyle = `rgba(255,255,255,${p.op})`;
        ctx.fill();
    });

    requestAnimationFrame(animate);
}
animate();

// ----------------------------------------------------
// MARKET COMMAND CENTER
// ----------------------------------------------------
const desktopTriggers = Array.from(document.querySelectorAll('.market-desktop-trigger'));
const mobileCards = Array.from(document.querySelectorAll('.mobile-market-card'));
const mobileDots = Array.from(document.querySelectorAll('.mobile-market-dot'));
const mobileMarketRail = document.getElementById('mobile-market-rail');

const mapFrameSets = {
    desktop: {
        'map-resort': document.getElementById('desktop-map-resort'),
        'map-water': document.getElementById('desktop-map-water'),
        'map-historic': document.getElementById('desktop-map-historic')
    },
    mobile: {
        'map-resort': document.getElementById('mobile-map-resort'),
        'map-water': document.getElementById('mobile-map-water'),
        'map-historic': document.getElementById('mobile-map-historic')
    }
};

const marketLabelEls = {
    desktop: document.getElementById('desktop-map-label'),
    mobile: document.getElementById('mobile-map-label')
};
const marketSubcopyEls = {
    desktop: document.getElementById('desktop-map-subcopy'),
    mobile: document.getElementById('mobile-map-subcopy')
};
const marketChipEls = {
    desktop: document.getElementById('desktop-map-chip')
};

const marketData = mobileCards.map((card, index) => ({
    index,
    target: card.dataset.target,
    label: card.dataset.label,
    icon: card.dataset.icon,
    subcopy: card.dataset.subcopy,
    link: card.dataset.link
}));

let activeMarketIndex = 0;

function updateMapFrames(frameSet, target) {
    Object.entries(frameSet).forEach(([key, frame]) => {
        if (!frame) return;
        const isActive = key === target;
        frame.style.opacity = isActive ? '1' : '0';
        frame.style.zIndex = isActive ? '10' : '0';
        frame.classList.toggle('is-visible', isActive);
    });
}

function updateMarketInfo(channel, label, icon, subcopy) {
    const labelEl = marketLabelEls[channel];
    const subcopyEl = marketSubcopyEls[channel];
    const chipEl = marketChipEls[channel];

    if (labelEl) {
        labelEl.innerHTML = `<i data-lucide="${icon}" class="w-3.5 h-3.5 text-gold"></i> Locating: ${label}`;
    }
    if (subcopyEl) {
        subcopyEl.textContent = subcopy;
    }
    if (chipEl) {
        chipEl.textContent = label;
    }
}

function applyDesktopActive(index) {
    desktopTriggers.forEach((trigger, triggerIndex) => {
        trigger.classList.toggle('is-active', triggerIndex === index);
    });
}

function applyMobileActive(index) {
    mobileCards.forEach((card, cardIndex) => {
        card.classList.toggle('active-card', cardIndex === index);
    });
    mobileDots.forEach((dot, dotIndex) => {
        const isActive = dotIndex === index;
        dot.classList.toggle('active-dot', isActive);
        dot.setAttribute('aria-current', isActive ? 'true' : 'false');
    });
}

function setActiveMarket(index, persist = true) {
    const data = marketData[index];
    if (!data) return;

    updateMapFrames(mapFrameSets.desktop, data.target);
    updateMapFrames(mapFrameSets.mobile, data.target);
    updateMarketInfo('desktop', data.label, data.icon, data.subcopy);
    updateMarketInfo('mobile', data.label, data.icon, data.subcopy);
    applyDesktopActive(index);
    applyMobileActive(index);
    lucide.createIcons();

    if (persist) {
        activeMarketIndex = index;
    }
}

function previewDesktopMarket(index) {
    const data = marketData[index];
    if (!data) return;
    updateMapFrames(mapFrameSets.desktop, data.target);
    updateMarketInfo('desktop', data.label, data.icon, data.subcopy);
    applyDesktopActive(index);
    lucide.createIcons();
}

desktopTriggers.forEach((trigger, index) => {
    trigger.addEventListener('mouseenter', () => previewDesktopMarket(index));
    trigger.addEventListener('focus', () => previewDesktopMarket(index));
    trigger.addEventListener('mouseleave', () => setActiveMarket(activeMarketIndex, false));
    trigger.addEventListener('blur', () => setActiveMarket(activeMarketIndex, false));
    trigger.addEventListener('click', () => {
        setActiveMarket(index, true);
        const href = trigger.dataset.link;
        if (href) window.open(href, '_blank');
    });
});

function getCenteredMobileMarketIndex() {
    if (!mobileMarketRail || !mobileCards.length) return 0;
    const railRect = mobileMarketRail.getBoundingClientRect();
    const railCenter = railRect.left + railRect.width / 2;

    let closestIndex = 0;
    let closestDistance = Infinity;

    mobileCards.forEach((card, index) => {
        const rect = card.getBoundingClientRect();
        const cardCenter = rect.left + rect.width / 2;
        const distance = Math.abs(cardCenter - railCenter);
        if (distance < closestDistance) {
            closestDistance = distance;
            closestIndex = index;
        }
    });

    return closestIndex;
}

if (mobileMarketRail && mobileCards.length && mobileDots.length) {
    let railTicking = false;

    const syncMobileRail = () => {
        const activeIndex = getCenteredMobileMarketIndex();
        setActiveMarket(activeIndex, true);
        railTicking = false;
    };

    mobileMarketRail.addEventListener('scroll', () => {
        if (!railTicking) {
            window.requestAnimationFrame(syncMobileRail);
            railTicking = true;
        }
    }, { passive: true });

    mobileDots.forEach((dot, index) => {
        dot.addEventListener('click', () => {
            const card = mobileCards[index];
            if (!card) return;
            card.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
            setActiveMarket(index, true);
        });
    });

    mobileCards.forEach((card, index) => {
        card.addEventListener('click', (event) => {
            if (event.target.closest('a')) return;
            card.scrollIntoView({ behavior: 'smooth', inline: 'center', block: 'nearest' });
            setActiveMarket(index, true);
        });
    });

    window.addEventListener('resize', () => {
        setActiveMarket(getCenteredMobileMarketIndex(), true);
    });
}

setActiveMarket(0, true);

// ----------------------------------------------------
// NAVBAR LOGIC
// ----------------------------------------------------
const navbar = document.getElementById('navbar');
const navBranding = document.getElementById('nav-branding');
window.addEventListener('scroll', () => {
    if (!navbar) return;
    if (window.scrollY > 50) {
        navbar.classList.add('glass-dark', 'py-2', 'md:py-3', 'ios-shadow', 'border-b', 'border-white/10');
        navbar.classList.remove('bg-transparent', 'py-4', 'md:py-6');
        if (navBranding) navBranding.classList.add('scale-[0.85]');
    } else {
        navbar.classList.remove('glass-dark', 'py-2', 'md:py-3', 'ios-shadow', 'border-b', 'border-white/10');
        navbar.classList.add('bg-transparent', 'py-4', 'md:py-6');
        if (navBranding) navBranding.classList.remove('scale-[0.85]');
    }
});

// ----------------------------------------------------
// MOBILE MENU + MODAL
// ----------------------------------------------------
function toggleMobileMenu() {
    const menu = document.getElementById('mobile-menu');
    const items = document.querySelectorAll('.mobile-menu-item');
    if (!menu) return;

    if (menu.classList.contains('opacity-0')) {
        menu.classList.remove('opacity-0', 'invisible');
        menu.classList.add('opacity-100', 'visible');
        items.forEach((item, index) => {
            setTimeout(() => {
                item.classList.remove('translate-y-8', 'opacity-0');
                item.classList.add('translate-y-0', 'opacity-100');
            }, 100 + (index * 75));
        });
    } else {
        Array.from(items).reverse().forEach((item, index) => {
            setTimeout(() => {
                item.classList.remove('translate-y-0', 'opacity-100');
                item.classList.add('translate-y-8', 'opacity-0');
            }, index * 50);
        });
        setTimeout(() => {
            menu.classList.remove('opacity-100', 'visible');
            menu.classList.add('opacity-0', 'invisible');
        }, (items.length * 50) + 200);
    }
}

function toggleClientModal() {
    const modal = document.getElementById('client-modal');
    if (modal) modal.classList.toggle('active');
}

// ----------------------------------------------------
// INTERSECTION OBSERVER
// ----------------------------------------------------
document.addEventListener('DOMContentLoaded', () => {
    const revealObserver = new IntersectionObserver((entries, observer) => {
        entries.forEach((entry) => {
            if (entry.isIntersecting) {
                entry.target.classList.add('active');
                observer.unobserve(entry.target);
            }
        });
    }, { root: null, rootMargin: '0px 0px -50px 0px', threshold: 0.1 });

    document.querySelectorAll('.reveal').forEach((el) => revealObserver.observe(el));

    setTimeout(() => {
        document.querySelectorAll('.reveal').forEach((el) => {
            if (el.getBoundingClientRect().top < window.innerHeight) el.classList.add('active');
        });
    }, 100);
});

// Time & Icons
lucide.createIcons();
setInterval(() => {
    const t = document.getElementById('currentTime');
    if (t) t.innerText = new Date().toUTCString();
}, 1000);

// ----------------------------------------------------
// FORM HANDLING
// ----------------------------------------------------
async function handleFormSubmit(event, fid, sid, type) {
    event.preventDefault();
    const btn = event.target.querySelector('button[type="submit"]');
    const originalText = btn.innerText;
    btn.innerHTML = '<i data-lucide="loader-2" class="w-4 h-4 animate-spin mx-auto text-charcoal"></i>';
    lucide.createIcons();
    btn.disabled = true;

    const formData = new FormData(event.target);
    formData.append('Form_Type', type);
    const plainFormData = Object.fromEntries(formData.entries());

    if (type === 'VIP Portal Access') {
        const validPIN = '8888';
        const userPIN = plainFormData.access_pin;
        setTimeout(() => {
            if (userPIN === validPIN) {
                const formFields = document.getElementById(fid);
                const successMsg = document.getElementById(sid);
                if (formFields) formFields.style.opacity = '0';
                setTimeout(() => {
                    if (formFields) formFields.classList.add('hidden');
                    if (successMsg) {
                        successMsg.classList.remove('hidden');
                        successMsg.classList.add('flex');
                        void successMsg.offsetWidth;
                        successMsg.style.animation = 'fadeIn 0.5s ease-out forwards';
                    }
                    setTimeout(() => {
                        window.location.href = 'https://ronheymann.heymannwilliams.com/';
                    }, 2000);
                }, 500);
            } else {
                btn.innerHTML = 'Invalid PIN. Access Denied.';
                btn.classList.replace('bg-gold', 'bg-red-600');
                btn.classList.replace('text-black', 'text-white');
                setTimeout(() => {
                    btn.innerHTML = originalText;
                    btn.disabled = false;
                    btn.classList.replace('bg-red-600', 'bg-gold');
                    btn.classList.replace('text-white', 'text-black');
                }, 2500);
            }
        }, 800);
        return;
    }

    try {
        await fetch('https://formspree.io/f/mbdannjr', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(plainFormData)
        });

        const formFields = document.getElementById(fid);
        const successMsg = document.getElementById(sid);
        if (formFields) formFields.style.opacity = '0';
        setTimeout(() => {
            if (formFields) formFields.classList.add('hidden');
            if (successMsg) {
                successMsg.classList.remove('hidden');
                successMsg.classList.add('flex');
                successMsg.style.animation = 'fadeIn 0.5s ease-out forwards';
            }
        }, 500);
    } catch (e) {
        btn.innerText = 'Error. Try Again.';
        btn.classList.replace('bg-gold', 'bg-red-600');
        btn.classList.replace('text-black', 'text-white');
        setTimeout(() => {
            btn.innerText = originalText;
            btn.disabled = false;
            btn.classList.replace('bg-red-600', 'bg-gold');
            btn.classList.replace('text-white', 'text-black');
        }, 3000);
    }
}
