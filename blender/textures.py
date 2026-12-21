import hashlib
import os

import bpy

import bnglink

TEX_DIR = os.path.join(os.path.dirname(os.path.realpath(__file__)), 'bng_textures')

_image_cache = {}


def _write_file(item):
    filepath, data = item
    with open(filepath, 'wb') as f:
        f.write(data)


def clear_cache(keep_images):
    for key, image in list(_image_cache.items()):
        if image not in keep_images:
            del _image_cache[key]
    if not os.path.isdir(TEX_DIR):
        return
    # Matching up to the first dot also keeps every frame of an image sequence (<name>.<frame>.<ext>)
    keep = tuple(os.path.basename(image.filepath).split('.')[0] + '.' for image in keep_images)
    for entry in os.scandir(TEX_DIR):
        if entry.is_file() and not entry.name.startswith(keep):
            os.remove(entry.path)


def save_textures(textures, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    images = [None] * len(textures)
    pending = []
    seen_keys = {}
    for i, tex in enumerate(textures):
        key = tex['key']
        image = _image_cache.get(key)
        if image is not None:
            images[i] = image
            continue
        if key in seen_keys:
            seen_keys[key].append(i)
            continue
        ext = '.png' if tex['mime'] == 'image/png' else '.jpg'
        digest = hashlib.sha1(str(key or tex.get('content_hash') or i).encode('utf-8')).hexdigest()[:16]
        filepath = os.path.join(out_dir, f'{i}_{digest}{ext}')
        seen_keys[key] = [i]
        pending.append((key, filepath, tex['data']))

    if pending:
        pool = bnglink.get_worker_pool() if len(pending) > 1 else None
        if pool is not None:
            list(pool.map(_write_file, ((fp, data) for _, fp, data in pending)))
        else:
            for _, fp, data in pending:
                _write_file((fp, data))
        for key, filepath, _ in pending:
            image = bpy.data.images.load(filepath)
            _image_cache[key] = image
            for idx in seen_keys[key]:
                images[idx] = image
    return images


def update_textures(images, updates):
    for update in updates:
        image = images[update['index']]
        with open(bpy.path.abspath(image.filepath), 'wb') as f:
            f.write(update['data'])
        image.reload()
